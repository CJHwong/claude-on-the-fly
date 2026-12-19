"""Slack frontend over Socket Mode. Replies as you (user token) or as the app
(bot token) — the kind is inferred from the token prefix."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import random
import re
import time
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import aiohttp
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_async_handlers import (
    AsyncConnectionErrorRetryHandler,
    AsyncRateLimitErrorRetryHandler,
)
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from claude_on_the_fly import button_presses, checks, logs, settings, slack_decisions
from claude_on_the_fly.agent import (
    DATA_DIR,
    MAX_ATTACHMENT_BYTES,
    Response,
    cached_skills,
    footer_parts,
    get_backend,
    inbox_path,
    persona_for,
    read_attachment,
    sender_marker,
    workspace_path,
    write_attachment,
)
from claude_on_the_fly.approvals import ApprovalRequest
from claude_on_the_fly.event_dedupe import ProcessedEvents
from claude_on_the_fly.heartbeat import live_pid
from claude_on_the_fly.jobs.core import Job, JobQueue, QueueRow
from claude_on_the_fly.jobs.registry import make_queue
from claude_on_the_fly.protocol import (
    Frontend,
    IncomingMessageHandler,
    LegacyWorkspace,
    nudge_notice,
)
from claude_on_the_fly.slack_failed_events import FailedSlackEvents
from claude_on_the_fly.slack_mrkdwn import (
    SLACK_MESSAGE_CHAR_LIMIT,
    SLACK_TEXT_FIELD_BYTES,
    fit_text_field,
    to_mrkdwn,
)
from claude_on_the_fly.slack_mrkdwn import split_blocks as _split_blocks
from claude_on_the_fly.slack_watermarks import (
    DEFAULT_MAX_AGE_SECONDS,
    MAX_CATCHUP_MESSAGES,
    SlackWatermarks,
    _event_time,
)
from claude_on_the_fly.source_event import SourceEvent

if TYPE_CHECKING:
    from claude_on_the_fly.orchestrator import Orchestrator

logger = logging.getLogger(__name__)

# Soft cap on turns admitted per thread. Once reached, inbound messages are
# gated (no agent run) until the user sends CONTINUE_COMMAND, which resets the
# counter. Counted where a message becomes a turn, not where a reply posts: a
# reply lands when the agent finishes, so a count kept there lagged the queue
# and two messages sent back to back both passed a thread already over budget.
DEFAULT_REPLY_SOFT_LIMIT = 10
CONTINUE_COMMAND = "$continue"
# How long the gate notice is held before it is posted. Off by default: 0 posts
# it the moment the message is gated, which is what this always did. Set it to a
# few seconds where people fire a question and leave -- posted instantly, the
# notice arrives while the sender still has the thread open, Slack marks it read
# on arrival, and they walk away with no unread badge believing the message is
# being worked on. Waiting until they have gone makes it an unread thread reply.
DEFAULT_REPLY_LIMIT_NOTICE_SECONDS = 0.0
# Ceiling on the gated-message backlog a thread keeps. The Continue button
# replays that backlog in order, so the events have to be held somewhere, and
# this bounds what one thread can pin on somebody who keeps typing past the gate.
# Past the cap the oldest gated message is dropped and never runs. Not an
# operator setting: a card that replays fifty turns is not a resume. The mention
# notice's replay backlog uses the same cap, for the same reason.
GATED_MSG_BACKLOG_MAX = 50
# Ceiling on the debounce above, timed from the first gated message. Somebody
# firing a message every three seconds would otherwise defer the notice for as
# long as they kept typing, and never learn the thread is gated. Not an operator
# setting: it is a guard on the delay, not a second thing to tune.
REPLY_LIMIT_NOTICE_MAX_HOLD = 30.0
# Channel kinds where a message only reaches the bot if it tags it. The one
# source of truth for the mention gate and for the reminder below.
TAG_REQUIRED_CHANNEL_TYPES = frozenset({"channel", "group"})
# How long an untagged channel message sits unanswered before the bot says why.
# 0, the default, turns the notice off entirely -- nothing is scheduled and no
# per-thread state is recorded, so an install that does not want the bot speaking
# unprompted in a channel pays nothing for it. When set, make it long: the sender
# is watching the thread for the reply they think is coming, and a notice posted
# into that wait is read on arrival and forgotten, while a couple of minutes of
# nothing means they have moved on and it lands as an unread ping.
DEFAULT_MENTION_NOTICE_SECONDS = 0.0
# Abort the in-flight turn. A plain-text prefix (not a slash command) so it
# works inside threads, where Slack blocks custom slash commands.
STOP_COMMAND = "$stop"
# Summarize the thread's history so later turns stop re-paying for all of it.
# Same prefix rationale as $stop, and on by default for the same reason: a
# long-running thread is exactly where nobody thinks to go looking for a setting.
COMPACT_COMMAND = "$compact"
# Pin this thread's conversation to another model or effort. A prefix rather
# than an exact match, unlike the two above, because the argument is the command:
# `$model opus` is the request. Same rationale as $stop for being plain text --
# it has to work inside threads, where Slack blocks custom slash commands, and a
# long thread is where the expensive model hurts most. Telegram spells the same
# command `/model`, because it delivers slash commands in every chat.
MODEL_COMMAND = "$model"
# Background-job trigger. The message tail is queued as a job that survives this
# chat turn — the worker (claude-jobs) runs it in a fresh session and replies
# into this thread when done. A plain-text prefix, same rationale as $stop: it
# works inside threads, where Slack blocks custom slash commands, and like $stop
# it is on by default rather than something each install has to discover.
#
# `SLACK_JOB_COMMAND` renames it; setting it *empty* turns the feature off
# entirely, which is the difference between "absent" and "present but blank" in
# `_resolve_job_command`. `checks._job_command_error` rejects values that cannot
# work as a trigger.
#
# Resolved per-instance in `SlackFrontend.__init__`, deliberately not bound here:
# an import-time constant cannot see a value that only `load_dotenv()` puts in
# the environment, and it made the constructor's job_queue seam unusable on its
# own.
DEFAULT_JOB_COMMAND = "$job"
# Marker on every forwarded mid-turn message. It goes in the message's `text=` as
# well as the block: that is what a mobile push shows, and a context block is
# styling, not a prefix.
INTERIM_PREFIX = "⏳"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Progress goes only where the audience asked for this turn. In a shared channel
# there is no reply budget protecting bystanders from it (interim posts do not
# increment one), so narration would land on people who never asked a question.
_INTERIM_CHANNEL_TYPES = frozenset({"im", "mpim"})


# Bot-token-only slash command, opt-in: unset registers no command at all, and
# the skill picker is reached from a message's "..." shortcut instead. When set
# it must match the command in the Slack app manifest — Slack does not namespace
# slash commands, so two installs sharing one command means the newest install
# wins and the older silently stops firing. `claude-slack --manifest` renders a
# manifest that agrees with this value. Under a user token the command is never
# received, so the $ prefixes above stay the only control surface.
def _positive_int(name: str, fallback: int) -> int:
    """A numeric setting, read per use so an edit lands without a restart.

    A junk value falls back and says so once per read rather than raising: these are
    a memory bound and a politeness limit, and neither is worth refusing to serve a
    message over.
    """
    raw = settings.get(name).strip()
    if not raw:
        return fallback
    try:
        value = int(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %d", name, raw, fallback)
        return fallback
    if value <= 0:
        logger.warning("%s=%d must be positive; using %d", name, value, fallback)
        return fallback
    return value


def _non_negative_float(name: str, fallback: float) -> float:
    """A duration setting, read per use. Same fallback-and-say-so contract as
    `_positive_int`, but zero is a meaningful value (post with no delay)."""
    raw = settings.get(name).strip()
    if not raw:
        return fallback
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, fallback)
        return fallback
    if not math.isfinite(value):
        # `float()` takes "nan" and "inf". A NaN hold survives `min()` against the
        # ceiling -- min(nan, 30) is nan -- and `asyncio.sleep(nan)` never wakes,
        # so the notice would be lost for every thread until a restart.
        logger.warning("%s=%s is not a finite number; using %s", name, value, fallback)
        return fallback
    if value < 0:
        logger.warning("%s=%s cannot be negative; using %s", name, value, fallback)
        return fallback
    return value


def reply_soft_limit() -> int:
    """Agent replies allowed per thread before inbound messages are gated."""
    return _positive_int("SLACK_REPLY_SOFT_LIMIT", DEFAULT_REPLY_SOFT_LIMIT)


def reply_limit_notice_seconds() -> float:
    """Seconds to hold the gate notice back before posting it. 0 posts it now."""
    return _non_negative_float(
        "SLACK_REPLY_LIMIT_NOTICE_SECONDS", DEFAULT_REPLY_LIMIT_NOTICE_SECONDS
    )


def mention_notice_seconds() -> float:
    """Seconds an untagged channel message waits for a "you need to tag me"
    notice. 0 disables the notice."""
    return _non_negative_float(
        "SLACK_MENTION_NOTICE_SECONDS", DEFAULT_MENTION_NOTICE_SECONDS
    )


def session_cap() -> int:
    """Live threads whose per-session state is retained before LRU eviction."""
    return _positive_int("SLACK_SESSION_CAP", DEFAULT_SESSION_CAP)


def slash_command() -> str | None:
    """The registered slash command, or None when none is configured.

    Read once, at `start`, because registering it is a handshake with Slack rather
    than a local decision -- which is why `slack.slash_command` is in
    `settings.RESTART_REQUIRED` and an edit to it earns a restart notice instead of
    silently pointing at a command nothing is listening for.
    """
    return settings.get("SLACK_SLASH_COMMAND") or None


# The 185 default spinner verbs Claude Code ships with. Rendered by
# assistant.threads.setStatus as "<bot> is <verb>… (Ns)" while a turn runs, so
# the status is alive rather than a frozen "thinking". Source:
# github.com/wynandw87/claude-code-spinner-verbs (built-in defaults).
SPINNER_VERBS = (
    "Accomplishing",
    "Actioning",
    "Actualizing",
    "Architecting",
    "Baking",
    "Beaming",
    "Beboppin'",
    "Befuddling",
    "Billowing",
    "Blanching",
    "Bloviating",
    "Boogieing",
    "Boondoggling",
    "Booping",
    "Bootstrapping",
    "Brewing",
    "Burrowing",
    "Calculating",
    "Canoodling",
    "Caramelizing",
    "Cascading",
    "Catapulting",
    "Cerebrating",
    "Channeling",
    "Channelling",
    "Choreographing",
    "Churning",
    "Clauding",
    "Coalescing",
    "Cogitating",
    "Combobulating",
    "Composing",
    "Computing",
    "Concocting",
    "Considering",
    "Contemplating",
    "Cooking",
    "Crafting",
    "Creating",
    "Crunching",
    "Crystallizing",
    "Cultivating",
    "Deciphering",
    "Deliberating",
    "Determining",
    "Dilly-dallying",
    "Discombobulating",
    "Doing",
    "Doodling",
    "Drizzling",
    "Ebbing",
    "Effecting",
    "Elucidating",
    "Embellishing",
    "Enchanting",
    "Envisioning",
    "Evaporating",
    "Fermenting",
    "Fiddle-faddling",
    "Finagling",
    "Flambeing",
    "Flibbertigibbeting",
    "Flowing",
    "Flummoxing",
    "Fluttering",
    "Forging",
    "Forming",
    "Frolicking",
    "Frosting",
    "Gallivanting",
    "Galloping",
    "Garnishing",
    "Generating",
    "Germinating",
    "Gitifying",
    "Grooving",
    "Gusting",
    "Harmonizing",
    "Hashing",
    "Hatching",
    "Herding",
    "Honking",
    "Hullaballooing",
    "Hyperspacing",
    "Ideating",
    "Imagining",
    "Improvising",
    "Incubating",
    "Inferring",
    "Infusing",
    "Ionizing",
    "Jitterbugging",
    "Julienning",
    "Kneading",
    "Leavening",
    "Levitating",
    "Lollygagging",
    "Manifesting",
    "Marinating",
    "Meandering",
    "Metamorphosing",
    "Misting",
    "Moonwalking",
    "Moseying",
    "Mulling",
    "Mustering",
    "Musing",
    "Nebulizing",
    "Nesting",
    "Newspapering",
    "Noodling",
    "Nucleating",
    "Orbiting",
    "Orchestrating",
    "Osmosing",
    "Perambulating",
    "Percolating",
    "Perusing",
    "Philosophising",
    "Photosynthesizing",
    "Pollinating",
    "Pondering",
    "Pontificating",
    "Pouncing",
    "Precipitating",
    "Prestidigitating",
    "Processing",
    "Proofing",
    "Propagating",
    "Puttering",
    "Puzzling",
    "Quantumizing",
    "Razzle-dazzling",
    "Razzmatazzing",
    "Recombobulating",
    "Reticulating",
    "Roosting",
    "Ruminating",
    "Sauteing",
    "Scampering",
    "Schlepping",
    "Scurrying",
    "Seasoning",
    "Shenaniganing",
    "Shimmying",
    "Simmering",
    "Skedaddling",
    "Sketching",
    "Slithering",
    "Smooshing",
    "Sock-hopping",
    "Spelunking",
    "Spinning",
    "Sprouting",
    "Stewing",
    "Sublimating",
    "Swirling",
    "Swooping",
    "Symbioting",
    "Synthesizing",
    "Tempering",
    "Thinking",
    "Thundering",
    "Tinkering",
    "Tomfoolering",
    "Topsy-turvying",
    "Transfiguring",
    "Transmuting",
    "Twisting",
    "Undulating",
    "Unfurling",
    "Unravelling",
    "Vibing",
    "Waddling",
    "Wandering",
    "Warping",
    "Whatchamacalliting",
    "Whirlpooling",
    "Whirring",
    "Whisking",
    "Wibbling",
    "Working",
    "Wrangling",
    "Zesting",
    "Zigzagging",
)
# Max live threads whose per-session state we retain. Past this, the
# least-recently-active thread is evicted; it re-hydrates from scratch if it
# ever sees another message. Bounds memory in a long-running daemon.
DEFAULT_SESSION_CAP = 1000
# Retries a rate-limited Slack call gets before it gives up. Slack's own
# Retry-After sets the wait, so this bounds how long one call may block the
# turn's setup rather than how long it sleeps. Three covers the burst a queue of
# turns produces; a limit that outlasts three backoffs is an outage, not a burst.
RATE_LIMIT_RETRIES = 3
# Attempts a Slack call gets when the request itself times out. slack_sdk's
# built-in connection handler covers ServerConnectionError,
# ServerDisconnectedError and ClientOSError, but not asyncio.TimeoutError,
# which is what aiohttp raises when its 30 s ClientTimeout elapses. A timeout
# during a network flap therefore dropped the call on the first try: on
# 2026-10-26 three replies were lost in sixteen minutes this way, each after
# exactly 30 s.
TIMEOUT_RETRIES = 2
# Messages per history or replies page during catch-up. Slack recommends no
# more than 200; the cursor fetches the rest.
CATCHUP_PAGE_SIZE = 200
# Seconds of elapsed time between spinner-verb changes. The order is shuffled
# once per turn (at message-in); ticks just index into it by elapsed time.
STATUS_VERB_ROTATE_SECS = 4

# One reaction per state of a message, and four distinct states. Named rather
# than written inline at each call site, because the failure mode is two states
# sharing a glyph: an interrupted turn wearing the queue's hourglass cannot be
# told from one that is merely waiting its turn.
#
# `arrows_counterclockwise` for interrupted, because the cause is a restart and
# the recovery is automatic, which is exactly what it says.
#
# `lock` for gated, because the thread is closed to new turns until somebody
# resumes it. It must not be `eyes`: a gated message never runs, and eyes on it
# would say the work is in progress, which is the one thing the gate notice
# exists to deny.
QUEUED_EMOJI = "hourglass_flowing_sand"
RUNNING_EMOJI = "eyes"
INTERRUPTED_EMOJI = "arrows_counterclockwise"
GATED_EMOJI = "lock"

_DOWNLOAD_CHUNK = 64 * 1024

# `thread_broadcast` is a thread reply sent with "Also send to channel": the same
# message with the parent attached as `root`, which nothing here reads. It was
# missing until 2026-09-30, when a colleague's reply sent that way was dropped at
# the subtype filter and never reached the relay. Everything downstream treats it
# as the plain reply it is: same sender gates, same @mention gate, same thread.
_ALLOWED_SUBTYPES = {"file_share", "thread_broadcast"}
# A private key on a Continue replay's event dict: the text the sender typed,
# before `_replay_gated` put `$continue` in front of it. Slack never sends it.
_TYPED_TEXT_KEY = "_cotf_typed_text"
_FALLBACK_ERRORS = frozenset({"not_in_channel", "is_archived", "channel_not_found"})


# Trusted bots normally bypass the channel @mention gate. A per-bot policy can
# narrow that trust before any session or agent process is created, which is
# materially different from `silent_senders`: silence suppresses the reply to a
# plain message (and drops commands and taps), while this gate prevents the agent
# run itself.
_BOT_POLICY_MODES = frozenset({"all", "selective", "drop"})

# The one condition that is not a text match, so the one condition an operator
# cannot express as a pattern: whether this message addresses the agent. Every
# other condition is the operator's own vocabulary, written in their config.
_MENTION_CONDITION = "explicitly_mentions_agent"


@dataclass(frozen=True)
class _BotRule:
    """One operator-named pattern, and the audit reason its match produces."""

    name: str
    pattern: re.Pattern[str]


@dataclass(frozen=True)
class _BotPolicy:
    mode: str
    mentions_agent: bool
    process_if: tuple[_BotRule, ...]
    drop_before_ai: tuple[_BotRule, ...]
    audit_dropped_events: bool


def _bot_rules(
    value: object, *, field: str, bot_id: str, allow_mention: bool
) -> tuple[bool, tuple[_BotRule, ...]] | None:
    """Validate one list-valued bot-policy field into ordered rules.

    Returning None distinguishes an invalid field from a deliberately empty
    list. Order is preserved and first match wins, so an operator whose patterns
    overlap decides the precedence rather than inheriting a set's iteration
    order.

    Patterns compile with IGNORECASE and nothing else. DOTALL in particular is
    left off: a Slack message flattened from blocks and attachments puts
    unrelated words within a few characters of each other across newlines, and a
    `.` that crossed them matched a routine deal update as a support escalation.
    An operator who wants it writes `(?s)` in their own pattern.
    """
    if value is None:
        return False, ()
    if not isinstance(value, list):
        logger.error(
            "slack: ignoring bot policy for %s: %s must be a list", bot_id, field
        )
        return None

    mentions_agent = False
    rules: list[_BotRule] = []
    for item in value:
        if isinstance(item, str):
            if item.strip() == _MENTION_CONDITION and allow_mention:
                mentions_agent = True
                continue
            logger.error(
                "slack: ignoring bot policy for %s: %s entry %r must be a "
                "{name, match} mapping%s",
                bot_id,
                field,
                item,
                f" or {_MENTION_CONDITION!r}" if allow_mention else "",
            )
            return None
        if not isinstance(item, Mapping):
            logger.error(
                "slack: ignoring bot policy for %s: %s entry must be a mapping, got %s",
                bot_id,
                field,
                type(item).__name__,
            )
            return None

        # Cast rather than annotate: `isinstance(item, Mapping)` narrows a bare
        # `object` to a mapping of unknown keys, every `.get` below then fails to
        # match an overload, and a plain assignment cannot fix it because Mapping
        # is invariant in its key type. The check above is the runtime guarantee.
        entry = cast("Mapping[str, Any]", item)
        name = str(entry.get("name", "")).strip()
        expression = entry.get("match")
        if not name or not isinstance(expression, str) or not expression.strip():
            logger.error(
                "slack: ignoring bot policy for %s: %s entry needs a non-empty "
                "`name` and `match`",
                bot_id,
                field,
            )
            return None
        try:
            pattern = re.compile(expression, re.IGNORECASE)
        except re.error as exc:
            logger.error(
                "slack: ignoring bot policy for %s: %s entry %r has an invalid "
                "regular expression: %s",
                bot_id,
                field,
                name,
                exc,
            )
            return None
        rules.append(_BotRule(name, pattern))

    return mentions_agent, tuple(rules)


def _parse_bot_policy(bot_id: str, raw: object) -> _BotPolicy | None:
    """Parse a single ``slack.bot_policies.<B...>`` block.

    None means no usable policy, so the existing trusted-bot behaviour remains in
    force. That fallback is deliberately fail-visible rather than fail-drop: a
    malformed optimization must not discard work.
    """
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        logger.error(
            "slack: ignoring bot policy for %s: expected a mapping, got %s",
            bot_id,
            type(raw).__name__,
        )
        return None
    # See `_bot_rules` for why this is a cast.
    policy = cast("Mapping[str, Any]", raw)
    mode = str(policy.get("mode", "all")).strip()
    if mode not in _BOT_POLICY_MODES:
        logger.error(
            "slack: ignoring bot policy for %s: unknown mode %r (expected one of %s)",
            bot_id,
            mode,
            sorted(_BOT_POLICY_MODES),
        )
        return None

    processed = _bot_rules(
        policy.get("process_if"), field="process_if", bot_id=bot_id, allow_mention=True
    )
    dropped = _bot_rules(
        policy.get("drop_before_ai"),
        field="drop_before_ai",
        bot_id=bot_id,
        allow_mention=False,
    )
    if processed is None or dropped is None:
        return None
    mentions_agent, process_if = processed
    _, drop_before_ai = dropped

    # Defaults to true. This gate discards work before the agent ever sees it, so
    # the first symptom of a pattern that does not match what the operator
    # expected is "the agent stopped answering my bot". At DEBUG there is nothing
    # in a normal log to explain it.
    audit = policy.get("audit_dropped_events", True)
    if not isinstance(audit, bool):
        logger.error(
            "slack: ignoring bot policy for %s: audit_dropped_events must be true or false",
            bot_id,
        )
        return None
    return _BotPolicy(mode, mentions_agent, process_if, drop_before_ai, audit)


def _bot_policy_decision(
    policy: _BotPolicy, *, text: str, user_id: str
) -> tuple[bool, str]:
    """Whether a trusted bot event may create an agent run, plus an audit reason.

    Unmatched drops. `drop_before_ai` therefore does not decide the drop, it
    names one: a matched rule replaces "unmatched" in the audit line so an
    operator reading the log can tell a known routine event from a message no
    rule describes.
    """
    if policy.mode == "all":
        return True, "mode_all"
    if policy.mode == "drop":
        return False, "mode_drop"

    if policy.mentions_agent and f"<@{user_id}>" in text:
        return True, "explicit_mention"

    for rule in policy.process_if:
        if rule.pattern.search(text):
            return True, rule.name

    for rule in policy.drop_before_ai:
        if rule.pattern.search(text):
            return False, rule.name
    return False, "unmatched"


# How many queued jobs a bare-trigger listing shows before it summarises the
# rest. A listing is a glance, not a report, and it competes with the rest of
# the thread for screen.
JOB_LIST_LIMIT = 10
# Cap on remembered tapped suggestion menus. A tap usually retires the menu, so
# the spent set only grows on marks that failed; the cap bounds it regardless.
# An evicted press is still a duplicate: the press ledger remembers it.
SUGGESTION_SPENT_CAP = 500
# The one line a presser sees, only them, for a press that dispatched nothing.
PRESS_NOT_COUNTED = {
    "duplicate": "This press was not counted: it repeats an earlier press.",
    # Unlike the other two, this press did reach the agent: only its record is
    # in doubt (a failed fsync can leave the bytes written).
    "ledger-write-failed": (
        "This press was passed on, but it may not have been recorded."
    ),
}
# Prompt characters per listed row. Long enough to recognise the job you asked
# for, short enough that ten of them stay one screen.
JOB_LIST_PROMPT_CHARS = 80


def _fmt_job_age(enqueued_at: datetime | None, now: datetime) -> str:
    """Coarse age for a listing: `12s`, `4m`, `3h`, `2d`, or `?` when the id
    carried no timestamp."""
    if enqueued_at is None:
        return "?"
    seconds = max(0, int((now - enqueued_at).total_seconds()))
    for size, suffix in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{suffix}"
    return f"{seconds}s"


def _resolve_job_command() -> str | None:
    """The background-job trigger, or None when the feature is switched off.

    Absent means the default; present-but-empty means off. The distinction is
    the opt-out — `SLACK_JOB_COMMAND=` in a `.env` is how an install that does
    not want a background-job trigger says so, and `get(name, default) or None`
    is what keeps those two cases apart.
    """
    configured = settings.lookup("SLACK_JOB_COMMAND")
    return (DEFAULT_JOB_COMMAND if configured is None else configured) or None


def _build_job_queue() -> JobQueue | None:
    """The producer's queue, or None when one cannot be built.

    `make_queue()` raises on an unrecognised `JOBS_QUEUE_KIND`. Now that the
    trigger is on by default, letting that propagate would mean a typo in the
    *jobs* configuration takes down the *Slack* daemon of an install that never
    thought about background jobs. Preflight catches the same mistake earlier
    and more legibly; this is the backstop for the paths that skip it, and it
    degrades to "no background jobs" rather than "no Slack".
    """
    try:
        return make_queue()
    except Exception as exc:
        logger.error(
            "slack: background jobs disabled — could not build the queue: %s", exc
        )
        return None


def _render_job_list(rows: list[QueueRow], channel: str, job_command: str) -> str:
    """The bare-trigger listing, as Slack mrkdwn.

    Scoped to `channel`: a listing prints other people's prompts verbatim, and
    in a shared channel the queue holds work from threads its readers were never
    part of. Jobs elsewhere are counted, never quoted, so the reader still knows
    the worker is busy without being shown what with.
    """
    usage = f"Usage: `{job_command} <task>` — runs in the background, replies here."
    here = [row for row in rows if row.origin.get("channel") == channel]
    elsewhere = len(rows) - len(here)

    lines: list[str] = []
    if not here:
        lines.append("No jobs queued from this channel.")
    else:
        now = datetime.now(UTC)
        shown = here[:JOB_LIST_LIMIT]
        lines.append(f"*{len(here)} job(s) from this channel:*")
        for row in shown:
            state = "running" if row.in_flight else "queued"
            prompt = (row.prompt or "").strip().replace("\n", " ") or "(no prompt)"
            if len(prompt) > JOB_LIST_PROMPT_CHARS:
                prompt = prompt[: JOB_LIST_PROMPT_CHARS - 1] + "…"
            lines.append(
                f"• `{state}` · {_fmt_job_age(row.enqueued_at, now)} · {prompt}"
            )
        if len(here) > len(shown):
            lines.append(f"_…and {len(here) - len(shown)} more._")
    if elsewhere:
        lines.append(f"_{elsewhere} job(s) queued from other channels._")
    lines.append(usage)
    return "\n".join(lines)


def _footer_blocks(response: Response) -> list[dict]:
    """The stats and tools lines that close a reply."""
    stats, tools = footer_parts(response, "slack")
    blocks: list[dict] = []
    if stats:
        blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": stats}]}
        )
    if tools:
        blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": tools}]}
        )
    return blocks


def _suggestion_blocks(labels: list[str]) -> list[dict]:
    """The follow-up buttons under a reply; none when the agent suggested none."""
    if not labels:
        return []
    return [
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": label},
                    "action_id": f"cotf-sugg:{i}",
                }
                for i, label in enumerate(labels)
            ],
        }
    ]


def _reply_messages(body: str, response: Response) -> list[tuple[str, list[dict]]]:
    """Render a Response as the messages Slack will take, in order.

    A message cap sits below the per-block one, so a long reply goes out as
    several messages instead of one oversized post that Slack rejects whole. The
    body goes out as the agent wrote it, in a `markdown` block: Slack parses it
    server-side, so a list becomes a real `rich_text_list` that indents, and a
    table becomes a real `table` block. Converting to mrkdwn first would throw
    both away.

    The stats/tools footer and the suggestion buttons ride the last message only.
    Repeated per message they read as noise, and the buttons would sit above the
    rest of the reply.
    """
    chunks = _split_blocks(body, limit=SLACK_MESSAGE_CHAR_LIMIT)
    last = len(chunks) - 1
    messages: list[tuple[str, list[dict]]] = []
    for index, chunk in enumerate(chunks):
        blocks: list[dict] = [{"type": "markdown", "text": chunk}]
        if index == last:
            blocks += _footer_blocks(response)
            blocks += _suggestion_blocks(response.suggestions)
        # The markdown block carries the chunk in full; the `text` fallback is
        # fitted under chat.update's 4,000-byte cap, because the suggestion-menu
        # retire re-sends it and Slack counts the cap in bytes, not characters.
        messages.append((fit_text_field(chunk), blocks))
    return messages


CONTINUE_ACTION_ID = "cotf-continue"


def _continue_button_value(channel: str, thread_ts: str | None) -> str:
    """Routing for the gate notice's button: the thread it resumes.

    Carried in the button `value` rather than derived from the tap's `message`
    field. Whether an ephemeral message's block_actions payload carries
    `thread_ts` is not something this code has verified, and deriving it wrong
    resumes the wrong session. Two ids, nothing secret, and the tap survives a
    restart for the same reason `_session_id_for` gives.
    """
    return f"{channel}|{thread_ts or ''}"


def _parse_continue_value(value: str) -> tuple[str, str | None] | None:
    """Split a button `value` back into (channel, thread_ts). None if malformed.

    A card outlives the process that drew it, so this parses what a previous
    build may have written. Anything that is not two fields is dropped by the
    caller rather than guessed at.
    """
    channel, _, thread = value.partition("|")
    if not channel or "|" in thread:
        return None
    return channel, thread or None


def _reply_limit_blocks(note: str, channel: str, thread_ts: str | None) -> list[dict]:
    """The gate notice: what happened, then one button to resume.

    The note goes in a `section` block rather than only in the message `text`.
    Slack renders `blocks` and stops rendering `text` as soon as blocks are
    present, so a card carrying only the actions block showed a bare button and
    never said what the limit was or what the button would do.

    One button, no menu: the notice has exactly one action, and the typed
    `$continue` prefix stays the alternative for anybody who would rather type.
    """
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": note}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Continue"},
                    "action_id": CONTINUE_ACTION_ID,
                    "value": _continue_button_value(channel, thread_ts),
                }
            ],
        },
    ]


REPLAY_ACTION_ID = "cotf-replay"


def _mention_notice_blocks(
    note: str, channel: str, thread_ts: str | None
) -> list[dict]:
    """The forgot-to-tag notice: what happened, then one button that runs the
    untagged messages as if they had carried the tag.

    Same shape as `_reply_limit_blocks`, and the note is in a `section` for the
    same reason. The routing is the thread only: the sender is whoever taps, and
    the card reaches nobody else.
    """
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": note}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Pick it up"},
                    "action_id": REPLAY_ACTION_ID,
                    "value": _continue_button_value(channel, thread_ts),
                }
            ],
        },
    ]


def _retire_suggestion_block(
    blocks: list[dict],
    label: str,
    *,
    mark: str = "✓",
    block_id: str = "",
    display: str = "",
    note: str = "",
) -> list[dict]:
    """Rebuild message blocks with the pressed menu collapsed to a status line.

    The whole pressed block goes on a tap, not just the tapped button: a second
    click must not send a second message. With `block_id`, only that actions
    block retires, and its status line keeps the id as `cotf-retired:<block_id>`
    so a reader can tell which menu was answered; other menus on the message stay
    live. Without one (or when no block carries it), every actions block retires,
    as before. The context block keeps the ✓ pick, and who made it, visible in
    the chat as history. The label is the clicked button's own text rather than
    something parsed out of the message body, so agent-rendered content is never
    re-read out of the payload.
    """
    text = f"{mark} {label} ({display})" if display else f"{mark} {label}"
    if note:
        text = f"{text} — {note}"
    targeted = bool(block_id) and any(
        b.get("type") == "actions" and b.get("block_id") == block_id for b in blocks
    )
    retired: list[dict] = []
    for block in blocks:
        if block.get("type") != "actions" or (
            targeted and block.get("block_id") != block_id
        ):
            retired.append(block)
            continue
        status: dict = {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": text}],
        }
        if targeted:
            status["block_id"] = f"cotf-retired:{block_id}"
        retired.append(status)
    return retired


# Slack only shows a short single line for an option description; keep it well
# under the 75-char hard cap and truncate on a word boundary with an ellipsis.
SKILL_DESC_MAXLEN = 72


def _one_line(text: str) -> str:
    """Collapse whitespace and truncate to one short line for Slack display."""
    text = " ".join(text.split())
    if len(text) <= SKILL_DESC_MAXLEN:
        return text
    return (
        text[:SKILL_DESC_MAXLEN].rsplit(" ", 1)[0] or text[:SKILL_DESC_MAXLEN]
    ) + "…"


def _literal(text: str) -> str:
    """Make `text` safe to drop inside a mrkdwn code span.

    Slack has no general mrkdwn escape, so the only thing that keeps a code span
    literal is denying it the character that ends it. Newlines go too: a span
    cannot survive one, and the tail would render as ordinary mrkdwn.

    Used for an approval subject, which is partly agent-reachable (a broker
    route-scope request carries the path tail the agent asked for). Without this
    the agent can close the span and style the operator's own prompt.
    """
    return " ".join(text.replace("`", "'").split())


# Slack rejects a section text over 3000 characters, so a long detail has to be
# cut somewhere. Leaves room for the marker below.
_BLOCK_TEXT_LIMIT = 2900


def _fit_block(text: str) -> str:
    """`text` short enough for a Block Kit section, and honest when it was cut.

    An approval detail is the one thing the operator has to read before granting,
    so a silent truncation is the worst possible failure here: the tail is where
    a suspicious path or an unexpected method would sit. Says so instead.
    """
    if len(text) <= _BLOCK_TEXT_LIMIT:
        return text
    dropped = len(text) - _BLOCK_TEXT_LIMIT
    return f"{text[:_BLOCK_TEXT_LIMIT]}\n[{dropped} more characters, see the log]"


def _fit_progress_chunk(text: str) -> str:
    """One chunk, small enough to be a whole progress message on its own.

    Both caps, because a chunk that clears neither has nowhere to go. A body that
    outgrows its message rolls into a NEW one carrying just the newest chunk, so
    an unbounded chunk would arrive over the cap there too and roll again on
    every later chunk — a message per gap, which is the behavior appending exists
    to replace. `_fit_block` alone does not bound it: 2900 CJK characters clear
    its character cap and are 8700 bytes, more than twice the byte one.
    """
    return fit_text_field(_fit_block(text))


def _progress_blocks(text: str) -> list[dict]:
    """The turn's progress message as Slack blocks: one context block."""
    return [{"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}]


def _progress_fits(text: str) -> bool:
    """Whether a grown progress body can still be sent as one edit.

    Two ceilings in two different units, and a body has to clear BOTH: a context
    block's text is capped in characters, and the `text` field the same request
    carries is capped in bytes. Which one binds depends on the script — 2900 CJK
    characters clear the character cap and are 8700 bytes, well over the byte one.
    Checking only bytes (what this did when a message was replaced rather than
    grown) would let `_fit_block` silently cut the tail of a body that is over the
    character cap, and the tail of an append-only timeline is the newest chunk in
    it: the one thing somebody watching a running turn is reading.
    """
    return (
        len(text) <= _BLOCK_TEXT_LIMIT
        and len(text.encode("utf-8")) <= SLACK_TEXT_FIELD_BYTES
    )


def _approval_headline(request: ApprovalRequest) -> str:
    """The card's first line.

    Leads with `origin` when the requester set one, because those subjects are
    digests: `pty:Bash:f5771755993b` as a headline tells the operator nothing, and
    it pushed the command -- the thing being decided -- onto a second line on a
    phone. A requester whose subject is already readable (a host, a command) sets
    no origin and keeps the subject up here.
    """
    if request.origin:
        return f"*Permission request*  ({_literal(request.origin)})"
    return f"*Permission request*\n`{_literal(request.subject)}`"


def _decided_text(request: ApprovalRequest) -> str:
    """What a retired card should say was decided.

    The scope when there is one, because that is the only text on the request that
    carries arguments. The subject otherwise -- an egress subject (`pypi.org:443`) is
    already the whole thing that was decided.
    """
    return request.scope or request.subject


def _approval_footer(request: ApprovalRequest) -> str:
    """Grant lifetime, and nothing else.

    An earlier version put the subject here, then a `Covers:` line in front of it to
    make a digest subject mean something. Both were duplication: the detail block
    above already *is* the command, so a tool card said the same thing three times --
    `(Bash)`, then `chmod 700 .`, then `Covers: bash:chmod 700 .  bash:chmod`.

    Nothing is lost by dropping them. The grant key and the full command are both on
    the GRANTED line in the log, and a retired card records the command
    (`_decided_text`), so the decision is still traceable without spending three
    lines of a phone screen on it.
    """
    return f"Grant lasts {request.ttl_seconds / 60:.0f} min and dies on restart."


def _skill_option_groups(skills: list[tuple[str, str]]) -> list[dict]:
    """Group (name, description) skills by plugin namespace into Block Kit
    option_groups (label = plugin, or 'user' for un-namespaced names).

    A static_select shows these browsable on open, and option_groups lift the
    flat 100-option cap (up to 100 groups x 100 options), so the whole list is
    reachable without typing. Value stays the full `plugin:skill` name so the
    forward matches what the agent expects.
    """
    grouped: dict[str, list[tuple[str, str, str]]] = {}
    for name, desc in skills:
        plugin, sep, short = name.partition(":")
        if not sep:
            plugin, short = "user", name
        grouped.setdefault(plugin, []).append((name, short, desc))
    groups: list[dict] = []
    for plugin in sorted(grouped):
        options = []
        for name, short, desc in sorted(grouped[plugin], key=lambda t: t[1])[:100]:
            option = {
                "text": {"type": "plain_text", "text": short[:75]},
                "value": name[:75],
            }
            if desc:
                option["description"] = {"type": "plain_text", "text": _one_line(desc)}
            options.append(option)
        groups.append(
            {"label": {"type": "plain_text", "text": plugin[:75]}, "options": options}
        )
    return groups[:100]


def _string_or(value: object, default: str) -> str:
    return value if isinstance(value, str) else default


def _session_key(channel: str, thread_ts: str | None) -> int:
    raw = f"{channel}:{thread_ts or 'root'}"
    return int(hashlib.sha256(raw.encode()).hexdigest()[:16], 16)


def _log_catchup_failure(task: asyncio.Task) -> None:
    """Log a catch-up task's exception, which nothing else reads."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error("catch-up failed: %s", error, exc_info=error)


def _advance[K](positions: dict[K, str], key: K, event_ts: str) -> None:
    """Move one catch-up position forward, never backward.

    The caller has already checked `event_ts` with `_event_time`.
    """
    previous_time = _event_time(positions.get(key, ""))
    if previous_time is None or float(event_ts) >= previous_time:
        positions[key] = event_ts


def _flatten_rich_elements(elements: list[dict]) -> str:
    """Flatten rich_text sub-elements into plain text."""
    parts: list[str] = []
    for el in elements or []:
        t = el.get("type")
        if t == "text":
            parts.append(el.get("text", ""))
        elif t == "user":
            parts.append(f"<@{el.get('user_id', '')}>")
        elif t == "link":
            parts.append(el.get("url", ""))
        elif t == "channel":
            parts.append(f"<#{el.get('channel_id', '')}>")
        elif "elements" in el:
            parts.append(_flatten_rich_elements(el.get("elements") or []))
    return "".join(parts)


def _text_from_blocks(blocks: list[dict]) -> str:
    """Extract plain text from block-kit blocks (sections, rich_text)."""
    parts: list[str] = []
    for block in blocks or []:
        btype = block.get("type")
        if btype == "rich_text":
            for element in block.get("elements") or []:
                if "elements" in element:
                    parts.append(_flatten_rich_elements(element.get("elements") or []))
        elif btype == "section":
            txt = block.get("text") or {}
            if txt.get("text"):
                parts.append(txt["text"])
    return "\n".join(p for p in parts if p)


def _text_from_context_block(block: dict) -> str:
    """Extract text from a context block's elements (plain_text/mrkdwn)."""
    parts: list[str] = []
    for el in block.get("elements") or []:
        if el.get("type") in ("plain_text", "mrkdwn"):
            txt = el.get("text")
            if txt:
                parts.append(txt)
    return " ".join(parts)


def _text_from_primary_blocks(blocks: list[dict]) -> str:
    """Extract text from non-rich_text blocks (section, header, context).

    rich_text blocks are skipped because they typically duplicate event.text
    in regular user messages. App posts and rich-block messages use the
    other block types, which is what we want to surface.
    """
    parts: list[str] = []
    for block in blocks or []:
        btype = block.get("type")
        if btype in ("section", "header"):
            txt = (block.get("text") or {}).get("text") or ""
            if txt:
                parts.append(txt)
        elif btype == "context":
            txt = _text_from_context_block(block)
            if txt:
                parts.append(txt)
    return "\n".join(parts)


def _is_forward_attachment(att: dict) -> bool:
    return bool(att.get("is_msg_unfurl")) or bool(
        att.get("channel_id") and att.get("ts")
    )


def _render_attachment(att: dict) -> str:
    """Render a non-forward attachment (app post, link preview) as plain text."""
    lines: list[str] = []
    if att.get("pretext"):
        lines.append(att["pretext"])
    if att.get("title"):
        lines.append(att["title"])
    if att.get("text"):
        lines.append(att["text"])
    if att.get("blocks") and not att.get("text"):
        block_text = _text_from_primary_blocks(att["blocks"])
        if block_text:
            lines.append(block_text)
    for field in att.get("fields") or []:
        title = field.get("title") or ""
        value = field.get("value") or ""
        if title and value:
            lines.append(f"{title}: {value}")
        elif value:
            lines.append(value)
    return "\n".join(lines)


def _flatten_primary_content(event: dict) -> str:
    """Capture block-kit / attachment content from the primary message.

    Surfaces app-bot posts, link unfurls, and rich-block messages that would
    otherwise be lost because event.text is empty or a degraded fallback.
    Skips attachments handled by _extract_forwards to avoid double-rendering.
    """
    parts: list[str] = []
    blocks_text = _text_from_primary_blocks(event.get("blocks") or [])
    if blocks_text:
        parts.append(blocks_text)
    for att in event.get("attachments") or []:
        if _is_forward_attachment(att):
            continue
        rendered = _render_attachment(att)
        if rendered:
            parts.append(rendered)
    return "\n".join(parts)


def _extract_forwards(event: dict) -> list[dict]:
    """Collect forwarded/quoted messages from event attachments and blocks.

    Returns a list of dicts with keys: channel_id, channel_name, ts,
    author_name, author_id, text. Missing fields default to empty strings.
    """
    forwards: list[dict] = []

    # Shape A: legacy attachments[] from "Share message to..." and permalink unfurls.
    for att in event.get("attachments") or []:
        is_unfurl = bool(att.get("is_msg_unfurl"))
        has_ref = bool(att.get("channel_id") and att.get("ts"))
        if not (is_unfurl or has_ref):
            continue
        body = att.get("text") or ""
        if not body and att.get("blocks"):
            body = _text_from_blocks(att["blocks"])
        if not body:
            continue
        forwards.append(
            {
                "channel_id": att.get("channel_id", ""),
                "channel_name": att.get("channel_name", ""),
                "ts": att.get("ts", ""),
                "author_name": att.get("author_name", ""),
                "author_id": att.get("author_id", ""),
                "text": body,
            }
        )

    # Shape B: top-level blocks[] with rich_text_quote elements.
    for block in event.get("blocks") or []:
        if block.get("type") != "rich_text":
            continue
        for element in block.get("elements") or []:
            if element.get("type") != "rich_text_quote":
                continue
            body = _flatten_rich_elements(element.get("elements") or [])
            if not body:
                continue
            forwards.append(
                {
                    "channel_id": "",
                    "channel_name": "",
                    "ts": "",
                    "author_name": "",
                    "author_id": "",
                    "text": body,
                }
            )

    return forwards


def _render_forward(fwd: dict) -> str:
    """Render a forwarded-message dict as a labeled XML block for the prompt."""
    lines: list[str] = ["<forwarded_message>"]
    src_bits: list[str] = []
    if fwd.get("channel_name"):
        src_bits.append(f"#{fwd['channel_name']}")
    if fwd.get("author_name"):
        src_bits.append(f"@{fwd['author_name']}")
    if fwd.get("ts"):
        src_bits.append(fwd["ts"])
    if src_bits:
        lines.append(f"  <source>{' · '.join(src_bits)}</source>")
    if fwd.get("channel_id"):
        lines.append(f"  <channel_id>{fwd['channel_id']}</channel_id>")
    if fwd.get("ts"):
        lines.append(f"  <thread_ts>{fwd['ts']}</thread_ts>")
    lines.append("  <body>")
    lines.append(fwd.get("text", ""))
    lines.append("  </body>")
    lines.append("</forwarded_message>")
    return "\n".join(lines)


class AsyncTimeoutRetryHandler(AsyncConnectionErrorRetryHandler):
    """Retry a Slack call that raised asyncio.TimeoutError.

    slack_sdk registers a connection-error handler by default, but its error
    types do not include timeouts. aiohttp raises asyncio.TimeoutError when the
    client's 30 s total timeout elapses, and that exception carries no message,
    so the existing log line recorded a blank reason and the reply was dropped.
    The parent is reused only for its retry plumbing; the error list is replaced.
    """

    def __init__(self, max_retry_count: int = TIMEOUT_RETRIES) -> None:
        super().__init__(
            max_retry_count=max_retry_count,
            error_types=[TimeoutError],
        )


class SlackFrontend(Frontend):
    def __init__(
        self,
        app_token: str,
        token: str,
        user_id: str,
        allowed_user_ids: set[str] | None = None,
        blocked_senders: set[str] | None = None,
        allowed_bot_ids: set[str] | None = None,
        silent_sender_ids: set[str] | None = None,
        bot_policies: Mapping[str, object] | None = None,
        job_command: str | None = None,
        job_queue: JobQueue | None = None,
    ) -> None:
        self._app_token = app_token
        self._user_id = user_id
        # Producer side of the background-jobs bridge. Trigger and queue resolve
        # together, here rather than at import: injecting a queue alone could
        # not switch the feature on, since the branch gated on the module
        # global, and a caller had to reach in and patch that too. Resolving at
        # construction also means a SLACK_JOB_COMMAND that only exists in .env
        # works — `main` loads DATA_DIR/.env before this runs, whereas the
        # import-time binding needed the value already in the environment.
        # `None` means "not specified, read the environment"; `""` means off.
        # Without that split a caller could rename the trigger but never
        # disable it, since every falsy override would fall through to the
        # default — the same absent-vs-blank distinction the setting itself makes.
        self._job_command = (
            job_command if job_command is not None else _resolve_job_command()
        ) or None
        # The same file queue the worker reads (make_queue), so the trigger and
        # claude-jobs agree on one inbox.
        self._job_queue: JobQueue | None = job_queue or (
            _build_job_queue() if self._job_command else None
        )
        # Access control is read per message, not pinned here, so adding a sender
        # to config.yaml takes effect on their next message instead of on the next
        # restart. A caller that passes a set is pinning it (every test does), and
        # `None` means "read the config" -- the same absent-vs-empty split the job
        # command makes, because an explicitly empty set is a real answer.
        self._pinned_allowed_user_ids = allowed_user_ids
        self._pinned_blocked_senders = blocked_senders
        self._pinned_allowed_bot_ids = allowed_bot_ids
        self._pinned_silent_sender_ids = silent_sender_ids
        self._pinned_bot_policies = bot_policies
        # bot_id -> (canonical config, parsed policy). Compiling an
        # operator's patterns on every event from a chatty bot is waste, and
        # re-validating one is worse: a typo used to log an error once per
        # message, forever, burying the rest of the Slack log.
        self._bot_policy_cache: dict[str, tuple[str, _BotPolicy | None]] = {}
        logger.debug(
            "init: user_id=%s, allowed_user_ids=%s, allow_all=%s, blocked_senders=%s, allowed_bot_ids=%s, silent_sender_ids=%s",
            user_id,
            self._allowed_user_ids,
            self._allow_all_senders,
            self._blocked_senders,
            self._allowed_bot_ids,
            self._silent_sender_ids,
        )
        # A bot token (xoxb-) replies as the app, so Bolt's own self-event
        # filter correctly drops our reply echoes — let it. A user token (xoxp-)
        # replies as the human, and we deliberately keep self-events so messages
        # typed from another Slack client still reach the agent; dedup of our own
        # replies then falls to _our_sent_timestamps (which _catchup relies on
        # regardless, since fetched history bypasses Bolt's filter).
        self._is_bot_token = token.startswith("xoxb-")
        self._app = AsyncApp(
            token=token, ignoring_self_events_enabled=self._is_bot_token
        )
        # slack_sdk ships one default handler, for connection errors. A 429 is
        # not one: without this, a rate-limited reactions.add or chat_update
        # raises, gets logged, and the mark simply never appears -- a dropped
        # :eyes: or a suggestion menu that stays clickable. Both are Tier 3
        # methods, so a burst of turns can reach the limit. The handler honours
        # Slack's own Retry-After.
        self._app.client.retry_handlers.append(
            AsyncRateLimitErrorRetryHandler(max_retry_count=RATE_LIMIT_RETRIES)
        )
        # The default connection-error handler does not cover timeouts, so a
        # request that waited out the 30 s client timeout was never retried and
        # the reply was lost (2026-10-26: three in sixteen minutes). Retrying a
        # timing-out POST can duplicate a message that did reach Slack; a rare
        # duplicate is the better trade against a reply the user never sees.
        self._app.client.retry_handlers.append(
            AsyncTimeoutRetryHandler(max_retry_count=TIMEOUT_RETRIES)
        )
        self._handler: AsyncSocketModeHandler | None = None
        self._on_message: IncomingMessageHandler | None = None
        self._recovery_task: asyncio.Task | None = None
        self._orchestrator: Orchestrator | None = None
        self._warm_task: asyncio.Task | None = None
        # The catch-up a Socket Mode `hello` starts. Held so it is not
        # collected mid-run, and so a test can await it.
        self._hello_task: asyncio.Task | None = None
        # From the Socket Mode `hello` frame. Catch-up skips this app's posts.
        self._app_id = ""
        self._sessions: OrderedDict[int, tuple[str, str | None]] = OrderedDict()
        # Slash commands have a channel but no thread timestamp. Remember the
        # most recent registered session in each channel, plus the one that is
        # currently running, so a slash command targets a real message or
        # command-anchor session instead of an unregistered root.
        self._our_sent_timestamps: deque[str] = deque(maxlen=500)
        self._processed_events_cache: tuple[Path, ProcessedEvents] | None = None
        self._ingesting_events: set[tuple[str, str]] = set()
        self._watermarks_cache: tuple[Path, SlackWatermarks] | None = None
        self._watermarks_restored = False
        self._failed_events_cache: tuple[Path, FailedSlackEvents] | None = None
        self._press_ledger_cache: tuple[Path, button_presses.PressLedger] | None = None
        self._active_channels: dict[str, str] = {}  # channel_id -> last event_ts
        # (channel_id, thread_ts) -> last event_ts. History omits thread replies.
        self._active_threads: dict[tuple[str, str], str] = {}
        self._channel_types: dict[str, str] = {}  # channel_id -> channel_type
        self._own_dm: dict[str, tuple[bool, float]] = {}
        # Membership is authorization state, not immutable channel metadata.
        # Cache definitive answers briefly, and never cache an answer produced by
        # an API failure.
        self._own_dm_ttl = 60.0
        self._connected_once = False
        self._workspace_names: dict[int, str] = {}
        # session -> the per-thread directory name this session had before
        # workspaces were shared, and the key its files move under. Both come
        # from the same resolution as the workspace name, so a thread that was
        # never resolved has neither and migrates nothing.
        self._legacy_workspace_names: dict[int, str] = {}
        self._thread_keys: dict[int, str] = {}
        self._sender_names: dict[int, str] = {}
        self._channel_contexts: dict[int, str] = {}
        # session -> channel name, or "" for a DM/group DM. Set alongside the
        # workspace name and read by `persona_source` to tell a channel (keyed by
        # id or name) from a DM (keyed by whoever is talking).
        self._channel_names: dict[int, str] = {}
        self._user_name_cache: dict[str, str] = {}  # slack user_id -> display name
        self._account_senders: dict[int, str] = {}
        self._session_sender_ids: dict[int, str] = {}  # session -> slack user_id
        self._dm_channels: dict[str, str] = {}  # slack user_id -> im channel id
        self._pending_msg: dict[
            int, deque[tuple[str, str]]
        ] = {}  # session -> FIFO of (channel, ts)
        self._pending_reply_suppressed: dict[int, deque[bool]] = {}
        # (channel, ts, block_id) -> None for suggestion menus already tapped.
        # The menu retire is a chat_update that can fail; this is the
        # synchronous guard that stops a re-tap from sending twice, and the press
        # ledger is its durable half across a restart or a cap eviction.
        self._spent_menus: dict[tuple[str, str, str], None] = {}
        self._in_flight: dict[int, tuple[str, str]] = {}
        self._in_flight_reply_suppressed: dict[int, bool] = {}
        # session -> (channel, ts, body) of the running turn's progress messages,
        # oldest first. `send_progress` appends each chunk to the last one, so the body
        # it already holds is carried here beside its ts: Slack has no "append"
        # call, only `chat.update` with a whole new body, so the adapter is the
        # only place that can know what that body currently is. `end_progress`
        # pops them at the end of every turn, so a later turn never edits a
        # message an earlier one left behind.
        self._progress_messages: dict[int, list[tuple[str, str, str]]] = {}
        # session -> turns handed to the agent. Counted at dispatch (`_charge_turn`)
        # rather than at the reply, so the gate reads a count that already
        # includes every message queued ahead of the one it is looking at.
        self._reply_counts: dict[int, int] = {}
        # session -> the gate notice waiting out its delay. One per thread, so a
        # sender who fires three messages into a gated thread gets one warning.
        self._gate_notices: dict[int, asyncio.Task[None]] = {}
        # session -> monotonic time the notice can no longer be deferred past.
        # Held across reschedules, which is what bounds the debounce.
        self._gate_deadlines: dict[int, float] = {}
        # session -> the gated messages, oldest first, held as the events
        # themselves so the Continue button can replay them exactly. A list
        # because a burst is several messages, and the card belongs to the thread:
        # one press has to recover everything the gate dropped, not just the last
        # one. Only the newest wears GATED_EMOJI, so a burst leaves one mark. The
        # resume paths pop the list, and that is what removes the reaction.
        self._gated_msgs: dict[int, list[dict]] = {}
        # session -> everyone who has tagged the bot in that thread. A set rather
        # than the last one: a later tagger must not silently take over an earlier
        # tagger's claim. See `_hint_mention_required`.
        self._mention_taggers: dict[int, set[str]] = {}
        # (session, user) -> that person's reminder waiting out its delay. Keyed
        # per person because two of them can be pending in one thread at once.
        self._mention_notices: dict[tuple[int, str], asyncio.Task[None]] = {}
        # (session, user) -> that person's untagged messages since their last tag,
        # oldest first, held as the events so the notice's button can replay them.
        # Kept apart from `_mention_notices` because a new untagged message
        # restarts the notice but must not lose the earlier messages.
        self._untagged_msgs: dict[tuple[int, str], list[dict]] = {}
        # nonce -> future awaiting an approve/deny click. Keyed by nonce so the
        # button's `value` stays opaque and a subject never has to be encoded
        # into a client-supplied field.
        self._pending_approvals: dict[str, asyncio.Future[bool]] = {}
        self._status_started: dict[int, float] = {}  # session -> turn start (mono)
        self._status_verbs: dict[int, list[str]] = {}  # session -> shuffled verbs

    @staticmethod
    def _skip(loud: bool, reason: str, *args: object) -> None:
        """Record a message the frontend will not act on.

        Ten branches in `_handle_message` can refuse a message, and every one
        of them logged at DEBUG. A deployed daemon runs at INFO -- measured on
        this install's own log, 0 DEBUG records in a full day -- so a message
        that was silently refused left no record at all, and "it never answered
        me" had nothing to read back. That is why the dedupe path could never
        be traced.

        `loud` marks the refusals that can swallow something a person
        deliberately sent, and those go to INFO. The routine ones stay at
        DEBUG: our own replies come back on every turn, and an untrusted bot
        posted 88 times in one day here. Promoting those too would bury the
        five that matter, and a log nobody can skim is the same as no log.
        """
        logger.log(logging.INFO if loud else logging.DEBUG, "skipped: " + reason, *args)

    def _senders(self, key: str, pinned: set[str] | None) -> set[str]:
        """One sender set: the pinned override, else the current config.

        Goes through `checks.resolve_slack_ids` so the deprecated split allowlists
        still merge exactly as they did at startup -- one resolver, not two that can
        drift.
        """
        if pinned is not None:
            return pinned
        return checks.resolve_slack_ids(settings.environment(), key)

    def _configured_senders(self) -> set[str]:
        """The one configured allowlist, before the human/bot prefix split."""
        return checks.resolve_slack_ids(
            settings.environment(), "SLACK_ALLOWED_SENDER_IDS"
        )

    @property
    def _allowed_user_ids(self) -> set[str]:
        """Human senders allowed to trigger the agent, plus the token's own id.

        One configured list routes by Slack id prefix: `B…` is a bot and takes the
        trusted-bot path below, everything else (`U…`/`W…`/`*`) is a human. The
        own-id union replaces an `.add(user_id)` mutation of the caller's set. With a
        bot token that id is the BOT's, which is why an operator has to list their own
        U… id (or `*`) for their DMs to get through.
        """
        pinned = self._pinned_allowed_user_ids
        base = (
            pinned
            if pinned is not None
            else {sid for sid in self._configured_senders() if not sid.startswith("B")}
        )
        return base | {self._user_id}

    @property
    def _allow_all_senders(self) -> bool:
        return "*" in self._allowed_user_ids

    @property
    def _blocked_senders(self) -> set[str]:
        """Blocks both humans (U…) and bots (B…) — a single sender denylist."""
        return self._senders("SLACK_BLOCKED_SENDER_IDS", self._pinned_blocked_senders)

    @property
    def _allowed_bot_ids(self) -> set[str]:
        """Bot senders that bypass the @mention gate, by `B…` prefix."""
        pinned = self._pinned_allowed_bot_ids
        if pinned is not None:
            return pinned
        return {sid for sid in self._configured_senders() if sid.startswith("B")}

    @property
    def _processed_ts(self) -> ProcessedEvents:
        """Event ids this install has acted on, surviving a restart.

        Cached against its own path rather than rebuilt per call the way
        `orchestrator._journal` is: a journal is a path and nothing else, while
        this reads its file on construction. Re-keying on the path keeps the
        one property `_journal` has, that a later redirection of DATA_DIR is
        still seen, without re-reading the set on every message.
        """
        path = DATA_DIR / "state" / "slack.events.json"
        cached = self._processed_events_cache
        if cached is None or cached[0] != path:
            cached = (path, ProcessedEvents(path))
            self._processed_events_cache = cached
        return cached[1]

    @property
    def _watermarks(self) -> SlackWatermarks:
        """Recent active conversations, surviving a daemon restart."""
        path = DATA_DIR / "state" / "slack.watermarks.json"
        cached = self._watermarks_cache
        if cached is None or cached[0] != path:
            cached = (path, SlackWatermarks(path))
            self._watermarks_cache = cached
        return cached[1]

    @property
    def _press_ledger(self) -> button_presses.PressLedger:
        """Counted button presses, one JSON line each, surviving a restart."""
        path = DATA_DIR / "state" / button_presses.LEDGER_NAME
        cached = self._press_ledger_cache
        if cached is None or cached[0] != path:
            cached = (path, button_presses.PressLedger(path))
            self._press_ledger_cache = cached
        return cached[1]

    @property
    def _press_marker(self) -> Path:
        return DATA_DIR / "state" / button_presses.MARKER_NAME

    def _record_press(self, record: dict) -> bool:
        """Append one press to the ledger; False when it was not recorded.

        A press with no channel or message ts has nothing to be keyed on and is
        not recorded. A failed write also withdraws the start-up marker, so a
        reader stops trusting a ledger that has stopped recording until a
        restart proves it writable again.
        """
        if not (record["channel"] and record["message_ts"]):
            return False
        try:
            self._press_ledger.append(record)
        except ValueError as exc:
            logger.warning("press ledger: could not record press: %s", exc)
            return False
        except OSError as exc:
            logger.warning("press ledger: could not record press: %s", exc)
            button_presses.withdraw_marker(self._press_marker)
            return False
        return True

    def _open_press_ledger(self) -> None:
        """Create the press ledger if absent, then write the start-up marker.

        The marker is written only once the ledger exists, so its presence says
        this running process records presses. A failure here costs the ledger,
        never the connection: presses still dispatch, and each one logs a
        `ledger-write-failed` drop line. A failure of the marker alone (no
        `ps`) leaves no marker, and presses are still recorded.
        """
        # An old marker goes first, so a failure below leaves none behind.
        button_presses.withdraw_marker(self._press_marker)
        try:
            self._press_ledger.ensure()
        except OSError as exc:
            logger.error("press ledger: cannot open at start: %s", exc)
            return
        try:
            button_presses.write_marker(
                self._press_marker, ledger_name=button_presses.LEDGER_NAME
            )
        except button_presses.StartTimeError as exc:
            logger.error(
                "press ledger: cannot write the start-up marker, which needs `ps` "
                "to read this process's start time: %s; no marker written, "
                "presses are still recorded",
                exc,
            )
        except OSError as exc:
            logger.error(
                "press ledger: cannot write the start-up marker: %s; no marker "
                "written, presses are still recorded",
                exc,
            )

    def _press_seen(self, key: tuple[str, str, str]) -> bool:
        """Whether the ledger already holds `key`.

        A ledger that cannot be read answers False, so duplicate protection is
        off until it reads again; the start-up marker is withdrawn then, exactly
        as for a failed append, so readers stop trusting it until a restart.
        """
        ledger = self._press_ledger
        seen = ledger.has(key)
        if ledger.read_failed:
            button_presses.withdraw_marker(self._press_marker)
        return seen

    @property
    def _failed_events(self) -> FailedSlackEvents:
        """Events whose handler raised before any side effect, for a retry."""
        path = DATA_DIR / "state" / "slack.failed_events.json"
        cached = self._failed_events_cache
        if cached is None or cached[0] != path:
            cached = (path, FailedSlackEvents(path))
            self._failed_events_cache = cached
        return cached[1]

    def _record_watermark(
        self, channel: str, event_ts: str, channel_type: str = "", thread_ts: str = ""
    ) -> None:
        """Advance the in-memory and durable catch-up positions together.

        The thread's position advances too, because the history call never
        returns replies. That includes a thread's root: the reply COTF posts
        under it starts a thread, and the sender's next reply lands there.
        """
        if channel_type:
            self._channel_types[channel] = channel_type
        if _event_time(event_ts) is None:
            return
        # A reply moves only its thread. Moving the channel too let a live reply
        # that lands during catch-up push the channel past a top-level message
        # the outage missed.
        if not thread_ts or thread_ts == event_ts:
            self._advance_position(channel, "", event_ts, channel_type)
        if thread_ts:
            self._advance_position(channel, thread_ts, event_ts, channel_type)

    def _advance_position(
        self, channel: str, thread_ts: str, event_ts: str, channel_type: str = ""
    ) -> None:
        """Move one channel ("" thread) or thread position, in memory and on disk."""
        if thread_ts:
            _advance(self._active_threads, (channel, thread_ts), event_ts)
        else:
            _advance(self._active_channels, channel, event_ts)
        self._watermarks.record(channel, event_ts, channel_type, thread_ts=thread_ts)

    def _restore_watermarks(self) -> int:
        """Merge recent persisted positions before the initial history scan."""
        if self._watermarks_restored:
            return 0
        self._watermarks_restored = True
        restored = 0
        for entry in self._watermarks.recent():
            if entry.thread_ts:
                _advance(
                    self._active_threads, (entry.channel, entry.thread_ts), entry.ts
                )
            else:
                _advance(self._active_channels, entry.channel, entry.ts)
            if entry.channel_type:
                self._channel_types[entry.channel] = entry.channel_type
            restored += 1
        return restored

    def _remember_sent_timestamp(self, event_ts: object) -> None:
        """Keep one COTF-authored Slack event out of live and restart catch-up."""
        if not isinstance(event_ts, str) or not event_ts:
            return
        self._our_sent_timestamps.append(event_ts)
        self._processed_ts.add(event_ts)

    @property
    def _silent_sender_ids(self) -> set[str]:
        return self._senders("SLACK_SILENT_SENDER_IDS", self._pinned_silent_sender_ids)

    def _is_silent(self, sender_id: str, bot_id: str = "") -> bool:
        """Whether this sender is listed in `silent_senders`.

        A silent sender is heard and never answered: a plain message runs a turn
        whose reply is not posted, and everything else they can send (a `$`
        command, a slash command, a shortcut, a button tap) is dropped where it
        enters, before it posts or reaches the orchestrator. A bot post is listed
        by its bot id, a person by their user id.
        """
        silent = self._silent_sender_ids
        return bool(bot_id and bot_id in silent) or sender_id in silent

    def _control_command(self, text: str) -> str | None:
        """Name the `$` command `text` is, or None for a plain message.

        The one parser: `_process_event`'s command branches dispatch on it, and
        the silent-sender drop asks it, so a command cannot be answered in one
        place and missed in the other. `$stop` and `$compact` match exactly;
        `$model`, the job trigger and `$continue` take arguments. The trigger is
        a command only while the job queue is on; otherwise it is plain text.
        Checked in the order the branches used to test them.
        """
        stripped = text.strip()

        def takes_args(command: str) -> bool:
            return stripped == command or stripped.startswith(command + " ")

        if stripped == STOP_COMMAND:
            return "stop"
        if stripped == COMPACT_COMMAND:
            return "compact"
        if takes_args(MODEL_COMMAND):
            return "model"
        job_command = self._job_command
        if job_command and self._job_queue is not None and takes_args(job_command):
            return "job"
        if takes_args(CONTINUE_COMMAND):
            return "continue"
        return None

    def _bot_policy(self, bot_id: str) -> _BotPolicy | None:
        """Return the bot's optional policy, re-reading operator config live."""
        policies: object
        if self._pinned_bot_policies is not None:
            policies = self._pinned_bot_policies
        else:
            policies = settings.operator("slack").get("bot_policies", {})
        if not isinstance(policies, Mapping):
            logger.error(
                "slack: ignoring bot_policies: expected a mapping, got %s",
                type(policies).__name__,
            )
            return None
        raw = policies.get(bot_id)
        # repr, not a hash: the block is a handful of keys, and an equal repr
        # means an equal parse. A miss costs one re-parse, never a wrong answer.
        canonical = repr(raw)
        cached = self._bot_policy_cache.get(bot_id)
        if cached is not None and cached[0] == canonical:
            return cached[1]
        policy = _parse_bot_policy(bot_id, raw)
        self._bot_policy_cache[bot_id] = (canonical, policy)
        return policy

    def set_orchestrator(self, orchestrator: object) -> None:
        from claude_on_the_fly.orchestrator import Orchestrator

        if not isinstance(orchestrator, Orchestrator):
            raise TypeError(f"Expected Orchestrator, got {type(orchestrator)}")
        self._orchestrator = orchestrator

    def workspace_name(self, chat_id: int) -> str:
        return f"slack/{self._workspace_names.get(chat_id, str(chat_id))}"

    def display_label(self, chat_id: int) -> str:
        """`slack/channel/C09AB… #general`, `slack/dm/U012… Hoss Huang`.

        The id stays in front: it keys the workspace directory and the tmux
        session, so the cell still matches what the rest of the dashboard
        shows. A group DM has no name of its own, so it is labelled by kind.
        A channel whose `conversations_info` call failed has its own id stored
        as the name, and printing that twice tells the operator nothing.
        """
        name = self.workspace_name(chat_id)
        kind = self._workspace_names.get(chat_id, "").split("/", 1)[0]
        if kind == "dm":
            sender = self._sender_names.get(chat_id, "")
            return f"{name} {sender}" if sender else name
        if kind == "mpim":
            return f"{name} group-dm"
        channel_name = self._channel_names.get(chat_id, "")
        if channel_name and not name.endswith(channel_name):
            return f"{name} #{channel_name}"
        return name

    def legacy_workspace(self, chat_id: int) -> LegacyWorkspace | None:
        name = self._legacy_workspace_names.get(chat_id)
        if name is None:
            return None
        return LegacyWorkspace(f"slack/{name}", self._thread_keys[chat_id])

    def sender_name(self, chat_id: int) -> str:
        return self._sender_names.get(chat_id, "unknown")

    def account_subjects(self, chat_id: int) -> tuple[str, str]:
        """Use immutable Slack identifiers rather than display names."""
        entry = self._sessions.get(chat_id)
        channel = entry[0] if entry is not None else ""
        return channel, self._account_senders.get(
            chat_id, self._session_sender_ids.get(chat_id, "")
        )

    def session_facts(self, chat_id: int) -> dict[str, str]:
        facts: dict[str, str] = {}
        entry = self._sessions.get(chat_id)
        if entry is not None:
            channel, thread_ts = entry
            kind = self._workspace_names.get(chat_id, "").split("/", 1)[0]
            label = {"dm": "dm", "mpim": "group-dm", "channel": "channel"}.get(
                kind, "conversation"
            )
            name = self._channel_names.get(chat_id, "")
            facts["conversation"] = f"{label} {channel}" + (f" #{name}" if name else "")
            facts["thread"] = thread_ts or "root"
        sender_id = self._session_sender_ids.get(chat_id)
        if sender_id:
            facts["sender_id"] = sender_id
        sender_name = self._sender_names.get(chat_id)
        if sender_name:
            facts["sender_name"] = sender_name
        return facts

    def sender_identity(self, chat_id: int) -> str:
        """Stable Slack user id used for prompt/memory routing."""
        return self._session_sender_ids.get(chat_id, str(chat_id))

    def channel_context(self, chat_id: int) -> str:
        return self._channel_contexts.get(chat_id, "dm")

    def persona_source(self, chat_id: int) -> Path | None:
        """The `slack.personas` file for this thread's channel, or None.

        Candidates are built per call, not cached with the rest of the session
        metadata: a DM's persona may be keyed on the sender, and that id is not
        always known at the moment the workspace name is (a message with no `user`
        field resolves the session without one). Reading it live means the persona
        lands as soon as the id does, and an edited config takes effect on the next
        message.
        """
        entry = self._sessions.get(chat_id)
        channel = entry[0] if entry else ""
        name = self._channel_names.get(chat_id, "")
        if name:
            keys = (channel, name)
        else:
            # DM or group DM. Its channel id is stable per conversation, so it can
            # be keyed directly; the sender id is what makes one person's DMs
            # separable from everyone else's.
            keys = (channel, self._session_sender_ids.get(chat_id, ""), "dm")
        return persona_for("slack", tuple(key for key in keys if key))

    def describe(self) -> dict[str, str]:
        from claude_on_the_fly.orchestrator import _redact_token

        allowed = (
            "*" if self._allow_all_senders else ",".join(sorted(self._allowed_user_ids))
        )
        return {
            "app_token": _redact_token(self._app_token),
            "token_kind": "bot" if self._is_bot_token else "user",
            "user_id": self._user_id,
            "allowed_users": allowed or "<none>",
            "blocked_senders": ",".join(sorted(self._blocked_senders)) or "<none>",
            "allowed_bots": ",".join(sorted(self._allowed_bot_ids)) or "<none>",
            "silent_senders": ",".join(sorted(self._silent_sender_ids)) or "<none>",
        }

    def _evict_stale_sessions(self) -> None:
        """Drop the least-recently-active threads once over the session cap.

        _sessions is an OrderedDict moved-to-end on every message, so the front
        is the oldest by last activity. Active threads (in-flight, or replied to
        recently) sit at the back and are never the eviction candidate.
        """
        while len(self._sessions) > session_cap():
            oldest_id = next(iter(self._sessions))
            self._forget_session(oldest_id)
            logger.debug("evicted stale session %s", oldest_id)

    def _remember_session(
        self, session_id: int, channel: str, thread_ts: str | None
    ) -> None:
        """Mark a thread as the most recently active, evicting past the cap.

        Every entry point that routes a turn goes through here, so a thread the
        cap evicted (or a process restart dropped) re-hydrates on next contact
        instead of being unreachable.
        """
        self._sessions[session_id] = (channel, thread_ts)
        self._sessions.move_to_end(session_id)
        self._evict_stale_sessions()

    def route_for(self, chat_id: int) -> dict:
        """What a pending turn has to be journaled with to be picked back up.

        Two things, and they are different. The thread (`channel`, `thread_ts`) is
        where the *reply* goes: `_session_key` is a one-way hash of that pair, so
        the chat id alone cannot address it again. `message_ts` is the message that
        *asked*, which is where the reactions go -- without it a resumed turn runs
        with no hourglass and no eyes, and the person cannot tell it came back.

        Empty when the session is unknown, which makes the turn unroutable and is
        why `restore_route` treats it as such.
        """
        entry = self._sessions.get(chat_id)
        if entry is None:
            return {}
        channel, thread_ts = entry
        route: dict = {"channel": channel, "thread_ts": thread_ts}
        pending = self._pending_msg.get(chat_id)
        if pending:
            # The newest entry is this turn's: the frontend appends it before
            # dispatching, so `route_for` runs after that append.
            route["message_ts"] = pending[-1][1]
            flags = self._pending_reply_suppressed.get(chat_id)
            if flags and flags[-1]:
                route["suppress_reply"] = True
        workspace = self._session_metadata(chat_id)
        if workspace is not None:
            route["workspace"] = workspace
        return route

    def _session_metadata(self, chat_id: int) -> dict | None:
        """What `_resolve_session_metadata` filled in, as one journalable dict.

        A replay runs before any message arrives to resolve the thread again,
        and `restore_route` is synchronous with no Slack client to ask. Carrying
        the resolved names with the turn is what keeps a replayed turn in the
        workspace the person was in: without them `workspace_name` falls back to
        `slack/<session key>`, a directory nothing else ever uses, and the turn
        runs in an empty one with no memory of the thread.
        """
        name = self._workspace_names.get(chat_id)
        if name is None:
            return None
        return {
            "name": name,
            "legacy": self._legacy_workspace_names.get(chat_id),
            "thread_key": self._thread_keys.get(chat_id, "root"),
            "sender_id": self._session_sender_ids.get(chat_id),
            "sender_name": self._sender_names.get(chat_id),
            "context": self._channel_contexts.get(chat_id),
            "channel_name": self._channel_names.get(chat_id),
        }

    def _restore_metadata(self, chat_id: int, workspace: object) -> None:
        """Put back what `_session_metadata` journaled. A route from before the
        field existed, or a junk one, leaves the tables alone: the next typed
        message resolves the thread, the same as it always did."""
        if chat_id in self._workspace_names or not isinstance(workspace, dict):
            return
        name = workspace.get("name")
        if not isinstance(name, str) or not name:
            return
        self._workspace_names[chat_id] = name
        self._thread_keys[chat_id] = _string_or(workspace.get("thread_key"), "root")
        self._channel_names[chat_id] = _string_or(workspace.get("channel_name"), "")
        optional = (
            ("legacy", self._legacy_workspace_names),
            ("sender_id", self._session_sender_ids),
            ("sender_name", self._sender_names),
            ("context", self._channel_contexts),
        )
        for key, table in optional:
            value = workspace.get(key)
            if isinstance(value, str) and value:
                table[chat_id] = value

    def restore_route(self, chat_id: int, route: dict) -> None:
        """Re-register a journaled turn so a replay behaves like a fresh message.

        The same move `_handle_suggestion_tap` makes for a button pressed after a
        restart: these tables are in memory and empty now, so what they held has
        to come back from whatever carried it. A route without a channel is dropped
        rather than registered as a half-session that `send` would fail on.

        Restoring `_pending_msg` is what makes the resume visible in the only place
        it should be. `notify_start` pops from it to swap the hourglass for eyes,
        and `notify_complete` clears them when the reply lands, so a resumed turn
        gets the same reaction lifecycle as any other and needs no announcement.
        """
        channel = route.get("channel")
        if not isinstance(channel, str) or not channel:
            logger.warning(
                "slack: pending turn for chat_id=%s has no channel, cannot restore",
                chat_id,
            )
            return
        thread_ts = route.get("thread_ts")
        self._remember_session(
            chat_id, channel, thread_ts if isinstance(thread_ts, str) else None
        )
        self._restore_metadata(chat_id, route.get("workspace"))
        message_ts = route.get("message_ts")
        if isinstance(message_ts, str) and message_ts:
            # Appended in replay order, because notify_start pops from the left.
            self._pending_msg.setdefault(chat_id, deque()).append((channel, message_ts))
            silent = bool(route.get("suppress_reply")) or self._is_silent(
                route.get("replay_user", ""), route.get("replay_bot", "")
            )
            self._pending_reply_suppressed.setdefault(chat_id, deque()).append(silent)

    def _forget_session(self, session_id: int) -> None:
        """Drop every per-session dict entry for one thread. All of this state
        is reconstructable, so a re-hydrating thread just re-resolves it."""
        self._sessions.pop(session_id, None)
        self._workspace_names.pop(session_id, None)
        self._legacy_workspace_names.pop(session_id, None)
        self._thread_keys.pop(session_id, None)
        self._sender_names.pop(session_id, None)
        self._channel_contexts.pop(session_id, None)
        self._channel_names.pop(session_id, None)
        self._session_sender_ids.pop(session_id, None)
        self._reply_counts.pop(session_id, None)
        self._cancel_gate_notice(session_id)
        self._cancel_thread_mention_notices(session_id)
        self._mention_taggers.pop(session_id, None)
        for key in [key for key in self._untagged_msgs if key[0] == session_id]:
            self._untagged_msgs.pop(key)
        self._pending_msg.pop(session_id, None)
        self._pending_reply_suppressed.pop(session_id, None)
        self._in_flight.pop(session_id, None)
        self._in_flight_reply_suppressed.pop(session_id, None)

    # --- Lifecycle ---

    async def start(self, on_message: IncomingMessageHandler) -> None:
        self._on_message = on_message
        self._open_press_ledger()

        @self._app.event({"type": "message"})
        async def handle_message(event):
            logger.debug("raw slack event: %s", event)
            await self._ingest_event(event)

        # Suggestion buttons render on every reply regardless of token kind,
        # and block_actions payloads reach both installs, so their handler is
        # registered unconditionally. The slash command + skill picker are an
        # app interaction only a bot-token install receives; a user token
        # never sees them, so registering would be dead weight.
        @self._app.action(re.compile(r"^cotf-sugg:"))
        async def handle_suggestion_action(ack, body):
            await ack()
            await self._on_suggestion_action(body)

        # The gate notice's Continue button. Same reasoning as the suggestion
        # buttons above: it renders on an ephemeral message under either token
        # kind, so the handler cannot live in the bot-token-only block.
        @self._app.action(re.compile(r"^cotf-continue$"))
        async def handle_continue_action(ack, body):
            await ack()
            await self._on_continue_action(body)

        # The mention notice's button. Ephemeral too, so registered for both.
        @self._app.action(re.compile(r"^cotf-replay$"))
        async def handle_replay_action(ack, body):
            await ack()
            await self._on_replay_action(body)

        if self._is_bot_token:
            self._register_app_interactions()
            self._warm_task = asyncio.create_task(self._warm_skills())

        self._handler = AsyncSocketModeHandler(self._app, self._app_token)
        self._handler.client.message_listeners.append(self._on_socket_message)
        from .recover import serve

        self._recovery_task = asyncio.create_task(
            serve(self, DATA_DIR / "state" / "slack-recovery")
        )
        await self._handler.start_async()
        logger.info("Slack connected via Socket Mode (user_id=%s)", self._user_id)

    def _register_app_interactions(self) -> None:
        """Register the bot-token-only surface: picker, shortcut, and (when
        slack.slash_command is set) the slash command.

        The view and shortcut callback ids are app-scoped, so they can't collide
        with another install and register unconditionally. The slash command is
        workspace-global and therefore opt-in."""
        app = self._app

        command = slash_command()
        if command:

            @app.command(command)
            async def handle_command(ack, command, body, respond):
                await self._handle_slash_command(ack, command, body, respond)

        @app.view("cof_picker")
        async def handle_picker_submit(ack, view):
            await self._handle_picker_submit(ack, view)

        @app.shortcut("cof_run_skill")
        async def handle_run_skill_shortcut(ack, shortcut):
            await self._handle_run_skill_shortcut(ack, shortcut)

        @app.action(re.compile(r"^cotf-(grant|deny)$"))
        async def handle_approval_action(ack, body):
            await ack()
            await self._on_approval_action(body)

        logger.info(
            "slack: skill picker registered (slash command: %s)",
            command or "off, use the message shortcut",
        )

    async def _warm_skills(self) -> None:
        """Populate the backend skill cache before the first picker opens.

        Slack gives an options request 3s; a cold probe spawns the CLI and can
        blow that, so the first picker would show an empty menu. Warming at
        startup makes the first real request hit the cache.
        """
        try:
            # force=True so a restart re-probes and picks up plugin changes,
            # rather than serving a stale (but within-TTL) cached list.
            names = await cached_skills(get_backend(), force=True)
            logger.info("slack: warmed %d skills for picker", len(names))
        except Exception:
            logger.exception("slack: skill warm failed")

    # --- Runtime permission approvals ---

    def _approval_target(self, chat_id: int | None) -> tuple[str, str | None] | None:
        """(channel, thread_ts) for an approval prompt, or None if nowhere to ask.

        The session's own thread, or nothing. There is deliberately no configured
        fallback channel: an approval is an interactive act, so work with no
        conversation behind it (cron, the job queue) has nobody to ask and denies
        instead. That keeps an unattended job from acquiring network access it
        was never granted, which a fallback channel would quietly allow.

        Landing in a shared channel is not a privilege leak: _on_approval_action
        re-checks the clicker against the allowed senders, so bystanders can read
        the prompt but cannot answer it.
        """
        if chat_id is None:
            return None
        session = self._sessions.get(chat_id)
        if session is None:
            return None
        channel, thread_ts = session
        return channel, thread_ts

    async def ask_approval(
        self, request: ApprovalRequest, chat_id: int | None = None
    ) -> bool:
        """Post Block Kit approve/deny buttons and wait for a click.

        Requires a bot token: interaction payloads only reach a bot-token
        install, so a user-token deployment has no way to receive the click and
        denies instead of hanging until the caller's timeout.
        """
        target = self._approval_target(chat_id)
        if target is None or not self._is_bot_token:
            logger.warning(
                "slack: approval denied (target=%s, bot_token=%s)",
                target,
                self._is_bot_token,
            )
            return False
        channel, thread_ts = target
        nonce = uuid4().hex[:12]
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending_approvals[nonce] = future
        posted = await self._post_approval(channel, thread_ts, request, nonce)
        granted = False
        try:
            granted = await future
        finally:
            # Also reached when the caller times out and cancels, so a stale
            # nonce cannot linger and be answered later. The prompt is retired in
            # here for the same reason: on the timeout path the cancellation used
            # to skip it, leaving a spent card with live-looking buttons in the
            # thread forever.
            self._pending_approvals.pop(nonce, None)
            try:
                await self._retire_approval(channel, posted["ts"], request, granted)
            except Exception:
                # Never let a cosmetic edit change the answer, but never lose it
                # either: `_retire_approval` already logs the Slack errors it
                # expects, so anything arriving here is a surprise and the one
                # place it would be visible is this log line.
                logger.exception("slack: retiring the approval prompt failed")
        return granted

    async def _post_approval(
        self,
        channel: str,
        thread_ts: str | None,
        request: ApprovalRequest,
        nonce: str,
    ) -> AsyncSlackResponse:
        """Post the approve/deny card. Pops the nonce if the post never lands."""
        try:
            return await self._post_approval_message(channel, thread_ts, request, nonce)
        except Exception:
            # Nothing will ever answer a card that was not posted, so the entry
            # would sit in _pending_approvals for the life of the daemon.
            self._pending_approvals.pop(nonce, None)
            raise

    async def _post_approval_message(
        self,
        channel: str,
        thread_ts: str | None,
        request: ApprovalRequest,
        nonce: str,
    ) -> AsyncSlackResponse:
        return await self._app.client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            # The detail names the host the agent asked for, so an unfurl would
            # have Slack fetch the very destination being gated, before any
            # decision is made. It also pushes the buttons off the first screen
            # on mobile, which is where these get answered.
            unfurl_links=False,
            unfurl_media=False,
            text=f"Permission request: {request.subject}",
            blocks=[
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": _approval_headline(request)},
                },
                {
                    # plain_text, so Slack parses no mrkdwn in it. Parts of a
                    # detail are agent-reachable -- a broker route-scope request
                    # carries the path tail the agent asked for -- and mrkdwn here
                    # would let the agent style the operator's own prompt, hiding
                    # the real subject behind formatting or a fake verdict line.
                    "type": "section",
                    "text": {"type": "plain_text", "text": _fit_block(request.detail)},
                },
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": _approval_footer(request)}],
                },
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {"type": "plain_text", "text": "Approve"},
                            "style": "primary",
                            "action_id": "cotf-grant",
                            "value": nonce,
                        },
                        {
                            "type": "button",
                            "text": {"type": "plain_text", "text": "Deny"},
                            "style": "danger",
                            "action_id": "cotf-deny",
                            "value": nonce,
                        },
                    ],
                },
            ],
        )

    async def _retire_approval(
        self, channel: str, ts: str, request: ApprovalRequest, granted: bool
    ) -> None:
        """Collapse the prompt to a one-line record of the decision.

        Editing rather than deleting keeps the decision visible in the thread
        where it was made. A `context` block rather than a `section` is what
        stops it reading as a second reply: Slack renders context in small grey
        text, so a spent card sits next to the answer as a status line instead of
        competing with it. The buttons go, so the prompt cannot be reused.
        """
        verdict = "approved" if granted else "denied"
        # The scope, not the subject. A subject is the grant key, scoped to the
        # program, so this line used to read "Permission approved: bash:chmod" -- a
        # record of a decision that does not say what was decided. The scope carries
        # the arguments.
        decided = _decided_text(request)
        try:
            await self._app.client.chat_update(
                channel=channel,
                ts=ts,
                text=f"Permission {verdict}: {decided}",
                blocks=[
                    {
                        "type": "context",
                        "elements": [
                            {
                                "type": "mrkdwn",
                                "text": (
                                    f"Permission *{verdict}*: `{_literal(decided)}`"
                                ),
                            }
                        ],
                    }
                ],
            )
        except SlackApiError as exc:
            logger.warning("slack: could not retire approval prompt: %s", exc)

    async def _on_approval_action(self, body: dict) -> None:
        """Resolve a pending approval from a button click."""
        actions = body.get("actions") or []
        if not actions:
            return
        sender_id = (body.get("user") or {}).get("id", "")
        # Only an allowed sender may widen policy. Anyone else who can see the
        # message in the channel must not be able to grant the agent a host.
        if not self._is_allowed(sender_id):
            logger.warning("slack: ignoring approval click from %s", sender_id)
            return
        if self._is_silent(sender_id):
            logger.info("slack: dropping approval click from silent %s", sender_id)
            return
        action = actions[0]
        nonce = action.get("value", "")
        future = self._pending_approvals.get(nonce)
        if future is None or future.done():
            logger.info("slack: approval click for unknown or settled nonce %s", nonce)
            return
        future.set_result(action.get("action_id") == "cotf-grant")

    async def _on_suggestion_action(self, body: dict) -> None:
        """Send a suggestion label from a button tap as the next message.

        Same dispatch gate as a typed message: the clicker must be an allowed
        sender, because the button lands in a thread anyone in the channel can
        see.
        """
        actions = body.get("actions") or []
        if not actions:
            return
        sender_id = (body.get("user") or {}).get("id", "")
        if not self._is_allowed(sender_id):
            logger.warning("slack: ignoring suggestion click from %s", sender_id)
            return
        # Dropped before the menu is retired: that edit is visible in the thread,
        # and a silent sender's tap must leave no trace there.
        if self._is_silent(sender_id):
            logger.info("slack: dropping suggestion click from silent %s", sender_id)
            return
        # The label comes straight from the clicked button's payload: it is
        # the label we rendered, so no per-message state and no index
        # round-trip is needed.
        label = (actions[0].get("text") or {}).get("text", "")
        if not label:
            logger.info("slack: suggestion click without a label, dropping")
            return
        if self._on_message is None:
            logger.warning("slack: suggestion click with no message handler wired")
            return
        chat_id = self._session_id_for(body)
        channel = (body.get("channel") or {}).get("id", "")
        # Slack gives a clicked button no selected state, so the pressed menu
        # is retired on any tap: its actions block collapses to a status line,
        # so nothing on it can be clicked twice, and the ✓ names the pick and
        # who made it for anyone scrolling back. The retire can fail (a
        # transient API error, a dropped scope), so the spent set and the press
        # ledger below are what actually enforce one press, one message.
        message = body.get("message") or {}
        ts = message.get("ts", "")
        action = actions[0]
        block_id = action.get("block_id", "")
        action_ts = action.get("action_ts", "")
        response_url = body.get("response_url", "")

        def drop(reason: str) -> None:
            logger.warning(
                button_presses.drop_line(
                    reason,
                    channel=channel,
                    message_ts=ts,
                    block_id=block_id,
                    action_ts=action_ts,
                    user=sender_id,
                )
            )

        # The key is checked and marked before the first `await`, so two
        # presses delivered together cannot both pass: the second finds the
        # first's mark even when the first is suspended later (registering an
        # unknown thread, below). From the ledger append to the dispatch nothing
        # awaits.
        key = (channel, ts, block_id)
        if channel and ts:
            if key in self._spent_menus or self._press_seen(key):
                drop("duplicate")
                await self._respond_ephemeral(
                    response_url, PRESS_NOT_COUNTED["duplicate"]
                )
                return
            self._spent_menus[key] = None
            if len(self._spent_menus) > SUGGESTION_SPENT_CAP:
                self._spent_menus.pop(next(iter(self._spent_menus)))
        thread_ts = message.get("thread_ts")
        display = (body.get("user") or {}).get("name", "")
        # A tap can arrive after a restart or a cap eviction emptied _sessions,
        # so the thread is registered here exactly as a typed message registers
        # it: the route, or send() has nowhere to reply, and the workspace, or
        # the turn runs in `slack/<session key>` instead of the conversation's
        # directory. The tap carries who pressed it, which is all a DM needs.
        if chat_id in self._workspace_names:
            self._remember_session(chat_id, channel, thread_ts)
        else:
            await self._enter_command_session(channel, sender_id, thread_ts)
        # Mirror the typed-message bookkeeping: one (channel, ts) and one
        # suppressed flag per dispatched turn, so notify_start pairs this
        # turn's reactions with its own message instead of the next one's.
        self._pending_msg.setdefault(chat_id, deque()).append((channel, ts))
        self._pending_reply_suppressed.setdefault(chat_id, deque()).append(False)
        # From the append to the dispatch nothing awaits, so a stop or a crash
        # cannot leave a recorded press that never reached the agent; the
        # retire, the one slow Slack call, goes last.
        recorded = self._record_press(
            {
                "v": button_presses.LEDGER_VERSION,
                "press_id": uuid4().hex,
                "action_ts": action_ts,
                "recorded_at": datetime.now(UTC).isoformat(),
                "team_id": (body.get("team") or {}).get("id", ""),
                "api_app_id": body.get("api_app_id", ""),
                "user_id": sender_id,
                "display": display,
                "channel": channel,
                "message_ts": ts,
                "thread_ts": thread_ts or ts,
                "message_user": message.get("user", ""),
                "message_bot_id": message.get("bot_id", ""),
                "block_id": block_id,
                "action_id": action.get("action_id", ""),
                "value": action.get("value", ""),
                "label": label,
            }
        )
        if not recorded:
            drop("ledger-write-failed")
        # THE INBOUND LOG LINE, in the same shape and at the same moment a typed
        # message writes one: at dispatch, so a tap the gate above dropped leaves
        # no line, exactly as a dropped message leaves none.
        #
        # `(button)` is load-bearing rather than decoration: a tap has no Slack
        # message behind it, so a line that looked exactly like a typed one would
        # send the next reader to a permalink that does not exist. It goes last
        # because the typed path already puts its own suffix there. The prefix
        # names the thread, as a typed line does; `menu-ts` names the menu the
        # tap answered, and is left out when the payload carries no message.
        menu = f" [menu-ts: {ts}]" if ts else ""
        logger.info(
            "slack %s/%s: %s%s %s (button)",
            channel,
            thread_ts or ts,
            sender_marker(sender_id, display),
            menu,
            label,
        )
        # Same sender marker a typed message carries, so the agent sees who
        # pressed the button. A tap is a turn like any other, so it pays the
        # thread's budget the same way, and is charged at the same point: a tap
        # queued behind a running turn must be counted before the next gate check.
        self._charge_turn(chat_id)
        await self._on_message(chat_id, f"{sender_marker(sender_id, display)} {label}")
        if not recorded:
            await self._respond_ephemeral(
                response_url, PRESS_NOT_COUNTED["ledger-write-failed"]
            )
        if not await self._retire_suggestion_menu(
            body,
            label,
            mark="✓" if recorded else "⚠",
            note="" if recorded else "not recorded",
            block_id=block_id,
            display=display,
        ):
            drop("retire-failed")

    async def _on_continue_action(self, body: dict) -> None:
        """Resume a gated thread from the gate notice's Continue button, and run
        every message the gate dropped.

        `_gated_msgs` holds the thread's backlog and is popped here, so a tap that
        follows a typed `$continue` finds nothing to replay: that is what stops the
        same message from being run twice. The card is the thread's, not the
        sender's, so any allowed person who presses it drains the whole backlog.

        Same dispatch gate as a typed message: the notice reaches one person, but
        the payload is client-supplied, so an allowed sender is checked here
        rather than assumed from who the card was addressed to.
        """
        actions = body.get("actions") or []
        if not actions:
            return
        sender_id = (body.get("user") or {}).get("id", "")
        if not self._is_allowed(sender_id):
            logger.warning("slack: ignoring continue click from %s", sender_id)
            return
        if self._is_silent(sender_id):
            logger.info("slack: dropping continue click from silent %s", sender_id)
            return
        routing = _parse_continue_value(actions[0].get("value", ""))
        if routing is None:
            logger.info("slack: continue click with unusable routing, dropping")
            return
        channel, thread_ts = routing
        session_id = _session_key(channel, thread_ts)
        self._reply_counts[session_id] = 0
        gated = self._cancel_gate_notice(session_id)
        await self._clear_gate_lock(gated)
        logger.info(
            "slack %s/%s: reply count reset via continue button", channel, thread_ts
        )
        if gated:
            await self._replay_gated(channel, gated)
        # Last, and never fatal: the thread is resumed by this point, and a card
        # that will not go away must not take that back.
        await self._delete_ephemeral(body.get("response_url", ""))

    async def _on_replay_action(self, body: dict) -> None:
        """Run the untagged messages from the mention notice's button, as if each
        had tagged the bot.

        The backlog is the tapper's own, keyed by who pressed rather than by a
        sender carried in the value: the card only reaches the person who forgot,
        and keying by the tapper means a forged payload can only replay the
        forger's own messages. The allowlist is still checked, because the
        payload is client-supplied.

        The backlog is popped, so a second tap is a no-op even when a replay was
        refused on the way through and so never reached the tag that clears it.
        """
        actions = body.get("actions") or []
        if not actions:
            return
        sender_id = (body.get("user") or {}).get("id", "")
        if not self._is_allowed(sender_id):
            logger.warning("slack: ignoring replay click from %s", sender_id)
            return
        if self._is_silent(sender_id):
            logger.info("slack: dropping replay click from silent %s", sender_id)
            return
        routing = _parse_continue_value(actions[0].get("value", ""))
        if routing is None:
            logger.info("slack: replay click with unusable routing, dropping")
            return
        channel, thread_ts = routing
        session_id = _session_key(channel, thread_ts)
        events = self._untagged_msgs.pop((session_id, sender_id), [])
        mention = f"<@{self._user_id}>"
        for event in events:
            # The reply budget is reset for every message, not once before the
            # loop. Each replay charges a turn on its way to the agent, so a
            # backlog longer than the limit would otherwise re-gate its own
            # tail: the first message runs, the rest land in the reply gate's
            # backlog, and this card is already spent. Somebody who has been
            # typing untagged is often at the limit already, which makes that
            # the common case rather than the corner.
            #
            # `_replay_gated` resets the same budget by prefixing every replay
            # with `$continue`, and that prefix is not usable here: its branch
            # also empties `_gated_msgs`, so borrowing it would make a tap on
            # this card silently discard the tagged messages the reply card was
            # still holding.
            self._reply_counts[session_id] = 0
            replay = dict(event)
            replay["text"] = f"{mention} {event.get('text') or ''}".strip()
            await self._ingest_event(replay, original_event=event, replayed=True)
            ts = str(event.get("ts") or "")
            logger.info(
                "replay: ran untagged message %s from %s (dispatched=%s)",
                ts,
                channel,
                ts in self._processed_ts,
            )
        if not events:
            logger.info(
                "slack %s/%s: replay click found no untagged messages from %s",
                channel,
                thread_ts,
                sender_id,
            )
        await self._delete_ephemeral(body.get("response_url", ""))

    async def _replay_gated(self, channel: str, events: list[dict]) -> None:
        """Run the messages the gate dropped, as if they had been sent again.

        Oldest first, so the backlog reaches the agent in the order it was typed.

        Every replay carries the `$continue` prefix, not only the first. The
        prefix is what resets the budget, and a backlog longer than the limit
        would otherwise re-gate its own tail on the way through.

        The stored events are replayed, so the text, the files, the forwards and
        the channel type are the ones the live path saw. The replay goes back
        through `_ingest_event` rather than straight to the agent: that re-runs
        the allowlist, the mention gate, the file downloads and the forwards.

        A copy, because `_ingest_event` is handed a dict the caller still holds
        and mutating the stored one would corrupt a later replay.
        """
        for event in events:
            ts = str(event.get("ts") or "")
            replay = dict(event)
            replay[_TYPED_TEXT_KEY] = event.get(
                _TYPED_TEXT_KEY, event.get("text") or ""
            )
            replay["text"] = f"{CONTINUE_COMMAND} {event.get('text') or ''}".strip()
            await self._ingest_event(replay, original_event=event, replayed=True)
            # `_ingest_event` returns nothing whether it ran the message or
            # dropped it, and every drop logs at debug. The ts is marked
            # processed on the one path that reaches the agent, so this is what
            # says which happened.
            logger.info(
                "continue: replayed gated message %s from %s (dispatched=%s)",
                ts,
                channel,
                ts in self._processed_ts,
            )

    async def _delete_ephemeral(self, response_url: str) -> None:
        """Take back an ephemeral card through the interaction's `response_url`.

        `delete_original` is the documented way to remove an ephemeral message,
        and it is the only handle available: the notice's `ts` is not kept, and
        an ephemeral message never enters channel history to be found again.

        Best-effort, and loud about failure. A card that outlives the thread it
        resumed is a visible bug, so the reason Slack gave has to reach the log.
        """
        if not response_url:
            logger.warning("delete_ephemeral: no response_url on the payload")
            return
        try:
            async with (
                aiohttp.ClientSession() as session,
                session.post(response_url, json={"delete_original": True}) as resp,
            ):
                if resp.status >= 400:
                    logger.warning(
                        "delete_ephemeral: response_url returned %s: %s",
                        resp.status,
                        await resp.text(),
                    )
        except Exception as exc:
            logger.warning("delete_ephemeral: could not reach response_url: %s", exc)

    async def _respond_ephemeral(self, response_url: str, text: str) -> None:
        """Answer a press with one line only the presser sees.

        Through the interaction's `response_url`, under the app's own identity,
        with `replace_original` off so the message pressed stays as it is.
        Best-effort and logged on failure, like `_delete_ephemeral`.
        """
        if not response_url:
            logger.warning("respond_ephemeral: no response_url on the payload")
            return
        payload = {
            "response_type": "ephemeral",
            "replace_original": False,
            "text": text,
        }
        try:
            async with (
                aiohttp.ClientSession() as session,
                session.post(response_url, json=payload) as resp,
            ):
                if resp.status >= 400:
                    logger.warning(
                        "respond_ephemeral: response_url returned %s: %s",
                        resp.status,
                        await resp.text(),
                    )
        except Exception as exc:
            logger.warning("respond_ephemeral: could not reach response_url: %s", exc)

    async def _retire_suggestion_menu(
        self,
        body: dict,
        label: str,
        *,
        mark: str = "✓",
        block_id: str = "",
        display: str = "",
        note: str = "",
    ) -> bool:
        """Rewrite the clicked message, collapsing the pressed menu to a status line.

        `mark` leads the line: ✓ for a counted pick, anything else for one that
        was not, so a reader scrolling back never takes one for the other.
        Returns whether the pressed block was retired as asked: False when the
        payload was incomplete, the update failed, or no block carried
        `block_id`. In that last case nothing is retired: collapsing every menu
        would put a check on menus nobody answered.
        """
        message = body.get("message") or {}
        channel = (body.get("channel") or {}).get("id", "")
        ts = message.get("ts", "")
        blocks = message.get("blocks")
        if not (channel and ts and blocks):
            # The one path that used to drop the ✓ with no trace anywhere. The
            # tap still routes, so the only evidence a menu was never retired is
            # this line.
            logger.warning(
                "slack: cannot retire suggestion menu, incomplete payload "
                "(channel=%r ts=%r blocks=%s)",
                channel,
                ts,
                "yes" if blocks else "no",
            )
            return False
        if block_id and not any(
            b.get("type") == "actions" and b.get("block_id") == block_id for b in blocks
        ):
            logger.warning(
                "slack: cannot retire suggestion menu, no block %r on %s",
                block_id,
                ts,
            )
            return False
        try:
            await self._app.client.chat_update(
                channel=channel,
                ts=ts,
                # Slack caps chat.update's text at 4,000 UTF-8 bytes
                # (msg_too_long) even though the character count the reference
                # names still reads fine, so the stored fallback is fitted
                # before it is re-sent. Replies posted since the fit-at-post
                # change carry a text that already fits; this is the backstop
                # for older messages still sitting in history with full-length
                # text.
                text=fit_text_field(message.get("text", "")),
                blocks=_retire_suggestion_block(
                    blocks,
                    label,
                    mark=mark,
                    block_id=block_id,
                    display=display,
                    note=note,
                ),
            )
        except Exception as exc:
            # The label is routed regardless; only the mark failed, and the
            # spent set keeps a re-tap from dispatching twice.
            logger.warning("slack: could not retire suggestion menu: %s", exc)
            return False
        return True

    def _session_id_for(self, body: dict) -> int:
        """The chat whose thread a button lives in.

        The button was rendered on a reply that `send` posted at the session's
        (channel, thread_ts), and _session_key is a pure function of that pair,
        so the id is derived from the tap itself. Deriving rather than looking up
        a live session is what makes a button outlive the process that drew it: a
        restart (or a session-cap eviction) empties _sessions, and a scan there
        would find nothing and silently drop the tap.
        """
        channel = (body.get("channel") or {}).get("id", "")
        thread = (body.get("message") or {}).get("thread_ts")
        return _session_key(channel, thread)

    def _is_allowed(self, sender_id: str) -> bool:
        """Single dispatch gate: only allowed senders reach the agent.

        Mirrors the message-path check in _ingest_event so every entry point
        (messages, slash command, shortcut, picker) enforces the same policy.
        """
        if sender_id in self._blocked_senders:
            return False
        return self._allow_all_senders or sender_id in self._allowed_user_ids

    async def _handle_slash_command(self, ack, command, body, respond) -> None:
        text = (command.get("text") or "").strip()
        channel = command.get("channel_id", "")
        user_id = command.get("user_id", "")
        logger.info(
            "slack: slash command text=%s channel=%s", logs.redact(text), channel
        )
        if not self._is_allowed(user_id):
            logger.info("slack: slash command from %s denied (not allowed)", user_id)
            await ack()
            await respond("Not authorized.")
            return
        if self._is_silent(user_id):
            # Acknowledged so Slack does not show the user an error, and nothing
            # else: no response, no anchor, no picker, no turn.
            logger.info("slack: slash command from silent %s dropped", user_id)
            await ack()
            return
        # A bare command opens the picker; anything else is forwarded verbatim as a
        # `/skill args` prompt. Turn control (stop/continue) is the $stop/$continue
        # text prefix instead, since it must work inside threads where slash
        # commands can't run.
        if not text:
            await ack()
            await self._open_skill_picker(body.get("trigger_id", ""), channel, user_id)
            return
        await ack()
        prompt = f"/{text}"
        thread_ts = await self._anchor_run(channel, None, f"Running `{prompt}`…")
        session_id = await self._enter_command_session(channel, user_id, thread_ts)
        if self._on_message:
            self._charge_turn(session_id)
            await self._on_message(session_id, prompt, unmarked=True)

    async def _handle_run_skill_shortcut(self, ack, shortcut) -> None:
        await ack()
        channel = (shortcut.get("channel") or {}).get("id", "")
        user_id = (shortcut.get("user") or {}).get("id", "")
        if not self._is_allowed(user_id):
            logger.info(
                "slack: run-skill shortcut from %s denied (not allowed)", user_id
            )
            return
        if self._is_silent(user_id):
            logger.info("slack: run-skill shortcut from silent %s dropped", user_id)
            return
        message = shortcut.get("message") or {}
        # A message shortcut carries the message it fired on; use its thread so
        # the run continues that thread (thread_ts for a reply, else its own ts).
        thread_ts = message.get("thread_ts") or message.get("ts")
        logger.info(
            "slack: run-skill shortcut channel=%s thread_ts=%s", channel, thread_ts
        )
        await self._open_skill_picker(
            shortcut.get("trigger_id", ""), channel, user_id, thread_ts
        )

    async def _open_skill_picker(
        self, trigger_id: str, channel: str, user_id: str, thread_ts: str | None = None
    ) -> None:
        if not trigger_id:
            return
        try:
            skills = await cached_skills(get_backend())
        except Exception:
            logger.exception("skill picker: failed to load skills")
            skills = []
        groups = _skill_option_groups(skills)
        # static_select shows the full grouped list on open (no typing). When
        # there are no skills, drop the select so the modal still renders.
        skill_block = (
            {
                "type": "input",
                "block_id": "skill",
                "label": {"type": "plain_text", "text": "Skill"},
                "element": {
                    "type": "static_select",
                    "action_id": "cof_skill",
                    "placeholder": {"type": "plain_text", "text": "pick a skill"},
                    "option_groups": groups,
                },
            }
            if groups
            else {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "No skills available."},
            }
        )
        view = {
            "type": "modal",
            "callback_id": "cof_picker",
            "private_metadata": f"{channel}:{user_id}:{thread_ts or ''}",
            "title": {"type": "plain_text", "text": "Run a skill"},
            "submit": {"type": "plain_text", "text": "Run"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [
                skill_block,
                {
                    "type": "input",
                    "block_id": "args",
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Arguments"},
                    "element": {"type": "plain_text_input", "action_id": "cof_args"},
                },
            ],
        }
        try:
            await self._app.client.views_open(trigger_id=trigger_id, view=view)
        except SlackApiError as exc:
            logger.error("views_open failed: %s", exc)

    async def _handle_picker_submit(self, ack, view) -> None:
        await ack()
        values = view.get("state", {}).get("values", {})
        selected = (
            values.get("skill", {}).get("cof_skill", {}).get("selected_option") or {}
        )
        skill = selected.get("value")
        args = values.get("args", {}).get("cof_args", {}).get("value") or ""
        channel, _, rest = (view.get("private_metadata") or "").partition(":")
        user_id, _, thread_ts = rest.partition(":")
        if not skill or not channel:
            return
        if not self._is_allowed(user_id):
            logger.info("slack: picker submit from %s denied (not allowed)", user_id)
            return
        if self._is_silent(user_id):
            logger.info("slack: picker submit from silent %s dropped", user_id)
            return
        prompt = f"/{skill} {args}".strip()
        thread_ts = await self._anchor_run(
            channel, thread_ts or None, f"Running `{prompt}`…"
        )
        session_id = await self._enter_command_session(channel, user_id, thread_ts)
        if self._on_message:
            self._charge_turn(session_id)
            await self._on_message(session_id, prompt, unmarked=True)

    async def _enter_command_session(
        self, channel: str, user_id: str, thread_ts: str | None = None
    ) -> int:
        """Register the session a command/shortcut forward targets.

        A slash command carries no thread_ts (channel/DM root); a message
        shortcut does, so it continues that thread. Mirrors _ingest_event's
        session bookkeeping so send() can route the reply and the agent gets a
        workspace + context.
        """
        session_id = _session_key(channel, thread_ts)
        self._remember_session(session_id, channel, thread_ts)
        sender = await self._resolve_sender(user_id) if user_id else "unknown"
        self._sender_names[session_id] = sender
        if user_id:
            self._session_sender_ids[session_id] = user_id
            self._account_senders.setdefault(session_id, user_id)
        channel_type = await self._channel_type(channel)
        await self._resolve_session_metadata(
            session_id, sender, user_id, channel, channel_type, thread_ts or ""
        )
        return session_id

    async def _channel_type(self, channel: str) -> str:
        cached = self._channel_types.get(channel)
        if cached:
            return cached
        try:
            info = await self._app.client.conversations_info(channel=channel)
            ch = info["channel"]
        except Exception as exc:
            logger.warning("channel_type: failed for %s: %s", channel, exc)
            return ""
        if ch.get("is_im"):
            kind = "im"
        elif ch.get("is_mpim"):
            kind = "mpim"
        elif ch.get("is_group") or ch.get("is_private"):
            kind = "group"
        else:
            kind = "channel"
        self._channel_types[channel] = kind
        return kind

    async def _is_bot_conversation(self, channel: str) -> bool:
        """Whether `channel` is a DM/group-DM the bot itself is in.

        A bot-token app that also holds the user-token grant receives the
        authorizing user's *other* DMs (with third parties) too, which are not
        addressed to the bot. conversations.info on the bot token resolves the
        bot's own DMs and returns channel_not_found / not_in_channel for ones it
        isn't in. Cache definitive answers briefly; unexpected API failures fail
        closed and are not cached.
        """
        cached = self._own_dm.get(channel)
        now = time.monotonic()
        if cached is not None and cached[1] > now:
            return cached[0]
        result = False
        try:
            info = await self._app.client.conversations_info(channel=channel)
            ch = info["channel"]
            result = bool(ch.get("is_im") or ch.get("is_mpim"))
        except SlackApiError as exc:
            if exc.response.get("error") in ("channel_not_found", "not_in_channel"):
                result = False
            else:
                logger.warning("is_bot_conversation: %s: %s", channel, exc)
                return False
        except Exception as exc:
            logger.warning("is_bot_conversation: %s: %s", channel, exc)
            return False
        self._own_dm[channel] = (result, now + self._own_dm_ttl)
        return result

    async def _on_socket_message(
        self, client: object, message: dict, raw: str | None
    ) -> None:
        """Start catch-up on each Socket Mode `hello`.

        `hello` is a connection frame, not an Events API event, so Bolt never
        passes it to an `app.event("hello")` handler. Catch-up was registered
        that way and never ran, on a start or a reconnect. The SDK calls every
        message listener for every frame, `hello` included.

        The SDK already runs each frame's listeners under `ensure_future`, so a
        long scan does not hold up live frames. The task is kept for `stop()`:
        a scan can be hundreds of Slack calls, and shutdown cancels it rather
        than waiting. Its failure is logged by the done callback, because a
        task's exception otherwise goes unread.

        The frame also names this app (`connection_info.app_id`). Catch-up uses
        it to skip the app's own posts.
        """
        if message.get("type") != "hello":
            return
        app_id = (message.get("connection_info") or {}).get("app_id")
        if isinstance(app_id, str) and app_id:
            self._app_id = app_id
        self._hello_task = asyncio.create_task(self._on_hello(message, None))
        self._hello_task.add_done_callback(_log_catchup_failure)

    async def _on_hello(self, event, say):
        if not self._connected_once:
            self._connected_once = True
            restored = self._restore_watermarks()
            # Always, even with nothing restored: events that failed before the
            # restart are stored apart from the watermarks, and the restart that
            # ships a handler fix is exactly when they must replay.
            logger.info(
                "Socket Mode: initial connection, running catch-up for %d recent conversation(s) and %d failed event(s)",
                restored,
                len(self._failed_events),
            )
            await self._catchup()
            return
        logger.info("Socket Mode: reconnected, running catch-up")
        await self._catchup()

    async def _ingest_event(
        self, event: dict, *, original_event: dict | None = None, replayed: bool = False
    ) -> None:
        # Reconnects can deliver the same event while its first copy awaits Slack.
        # Keep failed and gated events eligible for a later replay.
        event_key = (event.get("channel", ""), event.get("ts", ""))
        if event_key in self._ingesting_events:
            self._skip(True, "already ingesting channel=%s ts=%s", *event_key)
            return
        self._ingesting_events.add(event_key)
        try:
            await self._process_event(
                event, original_event=original_event, replayed=replayed
            )
        except Exception as exc:
            # Bolt catches this and keeps the daemon up, so a handler bug fails
            # every message in silence. Keep it for a retry, report it, then
            # re-raise so Bolt still logs its own line for the watchers that
            # match it.
            self._keep_failed_event(event)
            if self._orchestrator is not None:
                await self._orchestrator.note_handler_failure(exc)
            raise
        finally:
            self._ingesting_events.remove(event_key)
        if self._orchestrator is not None:
            self._orchestrator.note_handler_success()

    def _keep_failed_event(self, event: dict) -> None:
        """Store an event that raised, unless part of it already ran.

        `_process_event` marks an event processed at the point it hands off a
        turn or runs a command. Before that point nothing has a side effect, so
        a replay is safe. After it, a replay could run the turn twice.
        """
        channel = event.get("channel", "")
        ts = event.get("ts", "")
        if ts in self._processed_ts:
            logger.info(
                "slack %s/%s: handler failed, not kept for retry: already marked processed",
                channel,
                ts,
            )
            # A replayed copy that got this far must not replay again.
            self._failed_events.discard(channel, ts)
            return
        self._failed_events.record_failure(event)

    async def _process_event(
        self, event: dict, *, original_event: dict | None = None, replayed: bool = False
    ) -> None:
        subtype = event.get("subtype")
        bot_id = event.get("bot_id", "")
        # App/bot posts (HubSpot, Jira, etc.) arrive as subtype=bot_message with
        # no user field. Only let through bots trusted by bot_id and not blocked.
        # A bot's "Also send to channel" reply is a thread_broadcast with the same
        # bot_id and no user, and it is that bot's reply: it takes this path too.
        # On the person path its bot id became the sender, so a `*` allowlist let
        # any bot that tagged us through, past this list and its bot policy. A
        # broadcast that does carry a `user` is a person's (or an app bot's own
        # bot-user) reply and stays on the person path, as its plain reply does.
        is_bot_post = subtype == "bot_message" or (
            subtype == "thread_broadcast" and bool(bot_id) and not event.get("user")
        )
        is_trusted_bot = (
            is_bot_post
            and bot_id in self._allowed_bot_ids
            and bot_id not in self._blocked_senders
        )
        if is_bot_post:
            if not is_trusted_bot:
                self._skip(False, "untrusted %s bot_id=%s", subtype, bot_id)
                return
        elif subtype and subtype not in _ALLOWED_SUBTYPES:
            self._skip(False, "subtype=%s", subtype)
            return
        ts = event.get("ts", "")
        # A trusted bot post carries no `user`, so its bot id is the sender:
        # the same id the allowlist keyed on, and the id the DM workspace is
        # named after. An empty sender here became `users//` in the prompt
        # and, after a restart skipped the empty journaled value, the numeric
        # chat id.
        sender_id = event.get("user") or bot_id
        # Decided once, here, ahead of every gate below that can answer.
        silent = self._is_silent(sender_id, bot_id)
        # What the sender typed. A Continue replay carries it under a private key,
        # because the bridge puts `$continue` in front of the replay's text, and
        # that key survives the failed-event store with the rest of the dict.
        typed = str(event.get(_TYPED_TEXT_KEY, event.get("text", "")))
        untagged = False
        if ts in self._our_sent_timestamps:
            self._skip(False, "our own message ts=%s", ts)
            return
        if ts in self._processed_ts:
            self._skip(True, "already processed ts=%s", ts)
            return
        text = event.get("text", "")
        channel: str = event.get("channel", "")
        if not channel:
            self._skip(True, "no channel in event")
            return
        thread_ts: str = event.get("thread_ts") or ts
        channel_type: str = event.get("channel_type") or self._channel_types.get(
            channel, ""
        )
        forwards = _extract_forwards(event)
        # Snapshot before any await or routing rewrite. A button replay adds
        # a mention/$continue for routing; neither is original source text.
        source = original_event if original_event is not None else event
        profile = source.get("bot_profile") or {}
        source_event = SourceEvent(
            platform="slack",
            channel_id=source.get("channel", ""),
            ts=source.get("ts", ""),
            thread_ts=source.get("thread_ts") or source.get("ts", ""),
            text=source.get("text", ""),
            user=source.get("user", ""),
            bot_id=source.get("bot_id", ""),
            app_id=source.get("app_id", ""),
            subtype=source.get("subtype") or "",
            bot_profile_app_id=profile.get("app_id", ""),
            bot_profile_user_id=profile.get("user_id", ""),
            is_forwarded=bool(forwards),
            is_replayed=replayed,
        )
        extra_content = _flatten_primary_content(event)
        fwd_refs = ",".join(
            f"{f.get('channel_id') or '?'}/{f.get('ts') or '?'}" for f in forwards
        )
        logger.debug(
            "parsed: sender=%s channel=%s channel_type=%s thread_ts=%s text=%s forwards=%d forward_refs=%s",
            sender_id,
            channel,
            channel_type,
            thread_ts,
            text[:80],
            len(forwards),
            fwd_refs,
        )

        if is_trusted_bot:
            policy = self._bot_policy(bot_id)
            if policy is not None:
                policy_text = "\n".join(
                    part
                    for part in (
                        text,
                        extra_content,
                        *(str(fwd.get("text", "")) for fwd in forwards),
                    )
                    if part
                )
                process, reason = _bot_policy_decision(
                    policy, text=policy_text, user_id=self._user_id
                )
                if not process:
                    self._processed_ts.add(ts)
                    self._record_watermark(channel, ts, channel_type, thread_ts)
                    audit_log = (
                        logger.info if policy.audit_dropped_events else logger.debug
                    )
                    audit_log(
                        "slack bot pre-agent gate: decision=drop bot_id=%s channel=%s ts=%s reason=%s",
                        bot_id,
                        channel,
                        ts,
                        reason,
                    )
                    return
                # Same treatment the human mention path gives it below: the
                # agent gets the request, not the routing token that delivered
                # it. A bot accepted by `explicit_mention` used to hand the
                # agent a prompt still carrying the raw `<@U...>`.
                text = re.sub(f"<@{self._user_id}>\\s*", "", text).strip()
                untagged = True
                logger.info(
                    "trusted bot_message accepted: bot_id=%s policy_reason=%s",
                    bot_id,
                    reason,
                )
            else:
                logger.info("trusted bot_message accepted: bot_id=%s", bot_id)
        else:
            # Trusted bots are authorized above by bot_id and carry no user field,
            # so only humans reach the allow/block and @mention gates below.
            # Blocklist wins over the allowlist, so "*" can allow all but deny a few.
            if sender_id in self._blocked_senders:
                self._skip(True, "sender %s in blocked_senders", sender_id)
                return

            # Allowlist applies to all channel types, including DMs and group DMs.
            if not self._allow_all_senders and sender_id not in self._allowed_user_ids:
                self._skip(True, "sender %s not in allowed_user_ids", sender_id)
                return

            # Channels and groups additionally require an @mention.
            if channel_type in TAG_REQUIRED_CHANNEL_TYPES:
                mention = f"<@{self._user_id}>"
                if mention not in text:
                    self._skip(False, "no mention of %s in text", self._user_id)
                    if not silent:
                        await self._hint_mention_required(
                            channel, thread_ts, sender_id, event
                        )
                    return
                # Remember who tagged, so a later untagged message can be matched
                # against them rather than nudging whoever happened to speak next.
                # Added, never replaced: in a thread two people are both talking to
                # the bot in, whoever tags second must not cancel the first one's
                # standing as somebody who could plausibly forget.
                self._mention_taggers.setdefault(
                    _session_key(channel, thread_ts), set()
                ).add(sender_id)
                text = re.sub(f"<@{self._user_id}>\\s*", "", text).strip()
                untagged = True

            # Under a bot token the app also receives the authorizing user's own
            # DMs with third parties (via the user-token grant); those aren't
            # addressed to the bot. Only act on DMs the bot itself is in.
            if (
                self._is_bot_token
                and channel_type in ("im", "mpim")
                and not await self._is_bot_conversation(channel)
            ):
                self._skip(False, "%s is not a DM the bot is in", channel)
                return

        # A silent sender's control command is dropped here, before it can post an
        # acknowledgement or reach the orchestrator: no abort, compaction, model
        # pin, job or turn. `$continue <text>` goes whole, trailing text included.
        # Marked processed so a reconnect does not read it again. Judged on what
        # the sender typed, with the bot's tag taken off only where the gates
        # above took it off, so a replay or a retry is judged as the live message
        # was.
        said = re.sub(f"<@{self._user_id}>\\s*", "", typed) if untagged else typed
        if silent and self._control_command(said) is not None:
            logger.info(
                "slack %s/%s: dropped a command from silent %s",
                channel,
                thread_ts,
                sender_id,
            )
            self._processed_ts.add(ts)
            self._record_watermark(channel, ts, channel_type, thread_ts)
            return

        session_id = _session_key(channel, thread_ts)
        is_new_session = session_id not in self._sessions
        is_mid_thread = bool(event.get("thread_ts")) and event["thread_ts"] != ts
        self._remember_session(session_id, channel, thread_ts)
        # They tagged the bot, so they know how this works: drop their pending
        # "you need to tag me" notice rather than lecturing them about a mistake
        # they have already corrected. Only theirs. Somebody else in the thread who
        # forgot still has, and this message does nothing to fix that.
        self._cancel_mention_notice(session_id, sender_id)
        # And their untagged messages with it: the button replays what they sent
        # since their last tag, and this is that tag.
        self._untagged_msgs.pop((session_id, sender_id), None)
        logger.debug(
            "session: id=%s channel=%s thread_ts=%s", session_id, channel, thread_ts
        )

        # $stop aborts this thread's in-flight turn. Checked before the soft-limit
        # gate so a stop lands even when the thread is over budget. Works in
        # threads (it's a message, not a slash command).
        command = self._control_command(text)
        if command == "stop":
            logger.info("slack %s/%s: %s", channel, thread_ts, STOP_COMMAND)
            # Before the abort, like $compact: unmarked, every reconnect re-read
            # this stop and aborted whatever turn ran next.
            self._processed_ts.add(ts)
            self._record_watermark(channel, ts, channel_type, thread_ts)
            stopped = False
            if self._orchestrator is not None:
                stopped = await self._orchestrator.abort(session_id)
            await self._post_notice(
                channel,
                thread_ts,
                "Stopped the current turn." if stopped else "Nothing was running.",
            )
            return

        # $compact summarizes the thread's history in place. Queued as a turn
        # rather than answered here, so it gets the same reaction and live status
        # a reply would — a compaction is a couple of minutes of silence on a
        # large thread, and silence is indistinguishable from a hung daemon.
        # Ahead of the soft-limit gate for the same reason as $stop: a thread
        # over budget is the one that most needs this to still work.
        if command == "compact":
            logger.info("slack %s/%s: %s", channel, thread_ts, COMPACT_COMMAND)
            # This branch returns before the normal path's catch-up bookkeeping,
            # so mirror it here or a reconnect re-ingests the trigger and
            # compacts a second time.
            self._processed_ts.add(ts)
            self._record_watermark(channel, ts, channel_type, thread_ts)
            if self._orchestrator is None:
                await self._post_notice(
                    channel, thread_ts, "Not connected to a session yet."
                )
                return
            # Unlike $stop, a compaction needs to know *which workspace* this
            # thread's session lives in, and that name is only resolved here. The
            # normal path does this further down, past the point this branch
            # returns from — skipping it pointed the compaction at
            # `slack/<session_key>`, so every thread looked brand new.
            await self._identify_session(
                session_id,
                event,
                channel,
                channel_type,
                thread_ts,
                bot_id,
                is_trusted_bot,
            )
            self._pending_msg.setdefault(session_id, deque()).append((channel, ts))
            self._pending_reply_suppressed.setdefault(session_id, deque()).append(False)
            await self._orchestrator.on_compact(session_id)
            return

        # $model pins this conversation to another model or effort. A prefix match
        # rather than the exact equality the two above use, because the argument
        # is the whole point of the command: `$model opus` is a request, and
        # `$model the notes` is refused with the list of names that would work
        # instead of being answered as a message about notes. Ahead of the job
        # branch and the soft-limit gate for the reason the two above are: a
        # thread over budget is exactly one somebody may want to move to a
        # cheaper model. `checks._job_command_error` refuses a job trigger that
        # would collide with this prefix, so the two cannot both claim it.
        if command == "model":
            model_text = text.strip()
            logger.info("slack %s/%s: %s", channel, thread_ts, MODEL_COMMAND)
            # This branch returns before the normal path's catch-up bookkeeping,
            # so mirror it here or a reconnect re-ingests the command.
            self._processed_ts.add(ts)
            self._record_watermark(channel, ts, channel_type, thread_ts)
            if self._orchestrator is None:
                await self._post_notice(
                    channel, thread_ts, "Not connected to a session yet."
                )
                return
            # No session identification here, unlike $compact: a pin is keyed by
            # the conversation, not by its workspace, so nothing has to be
            # resolved to record which model this thread runs on.
            await self._post_notice(
                channel,
                thread_ts,
                self._orchestrator.on_model(
                    session_id, model_text[len(MODEL_COMMAND) :].split()
                ),
            )
            return

        # The job trigger queues a background job that outlives this chat turn;
        # the worker replies into this thread when done. Opt-in, so the whole
        # branch is skipped unless the trigger is set and a queue was built —
        # with the feature off the message falls through to the normal path and
        # is answered as ordinary text. Placed before the soft-limit
        # gate so enqueue+ack isn't blocked by the reply budget, and before the
        # message reaches self._pending_msg (slack.py) so there's no orphaned
        # pending entry / hourglass. sender_id (raw id) is already resolved and
        # authorized at the allow/block gate above; the resolved display `sender`
        # isn't assigned yet — and the notifier reads neither, so origin carries
        # sender_id.
        job_command = self._job_command
        if command == "job" and job_command and self._job_queue is not None:
            task = text.strip()[len(job_command) :].strip()
            # Unlike $stop, $job is not idempotent — a catchup re-ingest on
            # reconnect would enqueue a second job. Mirror the normal path's
            # catch-up bookkeeping (which this branch returns before reaching):
            # mark the ts processed (dedup), record the channel + watermark so
            # _catchup re-fetches it after a disconnect, and cache the channel
            # type so the recovered messages gate identically to the live path.
            self._processed_ts.add(ts)
            self._record_watermark(channel, ts, channel_type, thread_ts)
            if not task:
                # A bare trigger is somebody asking what is already running,
                # which is the one moment the answer is worth more than the
                # usage line — so show both.
                await self._post_notice(
                    channel,
                    thread_ts,
                    _render_job_list(
                        self._read_unfinished_jobs(), channel, job_command
                    ),
                )
                return
            job = Job(
                id=f"{time.time_ns()}-{uuid4().hex[:8]}",
                prompt=task,
                origin={
                    # `kind` names the producer for any reader listing the
                    # queue (the TUI's source column); the rest is routing the
                    # notifier reads back on completion.
                    "kind": "slack",
                    "channel": channel,
                    "thread_ts": thread_ts,
                    "sender_id": sender_id,
                },
            )
            try:
                self._job_queue.enqueue(job)
            except Exception as exc:
                logger.exception(
                    "slack %s/%s: job enqueue failed: %s", channel, thread_ts, exc
                )
                await self._post_notice(
                    channel,
                    thread_ts,
                    "Couldn't queue that job — check the worker logs.",
                )
                return
            logger.info("slack %s/%s: queued job %s", channel, thread_ts, job.id)
            # Promise a reply only if something can produce one. With the
            # trigger on by default, an install that never started the worker
            # would otherwise get "I'll reply here when it's done" on a job that
            # nothing will ever run — a failure that looks exactly like success.
            if live_pid("jobs") is None:
                notice = (
                    f"Queued job `{job.id}`, but no worker is running — it will "
                    "stay queued until one starts (`claude-tui start jobs`)."
                )
            else:
                notice = f"Queued job `{job.id}` — I'll reply here when it's done."
            await self._post_notice(channel, thread_ts, notice)
            return

        # Reply soft-limit gate. CONTINUE_COMMAND resets the counter and any
        # trailing text is processed as the next turn; otherwise, once the
        # thread is over budget we post the warning and stop here (no agent run).
        stripped = text.strip()
        if command == "continue":
            self._reply_counts[session_id] = 0
            # A notice still waiting out its delay would land after the thread
            # has already resumed, telling the user to send what they just sent.
            # The gated messages go with it: typing the command is somebody
            # asking to carry on, and the button is the way to ask for the
            # backlog. See `_on_continue_action` for the other half.
            await self._clear_gate_lock(self._cancel_gate_notice(session_id))
            text = stripped[len(CONTINUE_COMMAND) :].strip()
            logger.info(
                "slack %s/%s: reply count reset via continue", channel, thread_ts
            )
        elif self._reply_counts.get(session_id, 0) >= reply_soft_limit():
            logger.info(
                "slack %s/%s: reply soft-limit %d reached, gating message",
                channel,
                thread_ts,
                reply_soft_limit(),
            )
            # The position moves, so a reconnect does not re-read it and post the
            # notice again, and a restart does not run it without Continue. It
            # stays unprocessed: the Continue button replays it from the backlog.
            self._record_watermark(channel, ts, channel_type, thread_ts)
            await self._mark_gated(session_id, event)
            # A silent sender is gated with no notice, and must not replace one
            # already pending for somebody else in the thread.
            if not silent:
                self._schedule_reply_limit_warning(
                    session_id, channel, thread_ts, sender_id
                )
            return

        thread_context = ""
        if is_new_session and is_mid_thread:
            thread_context = await self._fetch_thread_context(channel, thread_ts, ts)

        sender = await self._identify_session(
            session_id, event, channel, channel_type, thread_ts, bot_id, is_trusted_bot
        )

        files = event.get("files") or []
        file_lines: list[str] = []
        if files:
            file_lines = await self._save_files(session_id, files)

        if not text and not forwards and not file_lines and not extra_content:
            self._skip(True, "empty text after processing")
            return

        self._session_sender_ids[session_id] = sender_id
        self._account_senders.setdefault(session_id, sender_id)

        cover_parts: list[str] = []
        if file_lines:
            cover_parts.extend(file_lines)
        if text:
            cover_parts.append(text)
        if extra_content:
            cover_parts.append(extra_content)
        cover = "\n".join(cover_parts)

        segments: list[str] = []
        if thread_context:
            segments.append(thread_context)
        segments.extend(_render_forward(f) for f in forwards)
        if cover:
            segments.append(f"{sender_marker(sender_id, sender)} {cover}")
        elif forwards:
            segments.append(sender_marker(sender_id, sender))
        final_text = "\n\n".join(segments)

        # Marked here, once the turn is built, not before building it: a raise
        # up to this point has run nothing, so `_ingest_event` keeps the event
        # for a retry. Past this line the turn is handed off, and a retry could
        # run it twice. Still before the `await` below, so a redelivery that
        # lands while the turn is handed off is a duplicate.
        self._processed_ts.add(ts)
        self._record_watermark(channel, ts, channel_type, thread_ts)

        self._pending_msg.setdefault(session_id, deque()).append((channel, ts))
        self._pending_reply_suppressed.setdefault(session_id, deque()).append(silent)
        preview = text[:80] if text else "(forward only)"
        fwd_marker = f" (+{len(forwards)} fwd)" if forwards else ""
        logger.info(
            "slack %s/%s: %s %s%s",
            channel,
            thread_ts,
            sender_marker(sender_id, sender),
            preview,
            fwd_marker,
        )
        if self._on_message:
            # Charged only on the path that reaches the agent, so a message the
            # frontend drops never spends the thread's budget.
            self._charge_turn(session_id)
            await self._on_message(session_id, final_text, source_event=source_event)

    async def _catchup(self) -> None:
        """Retry failed events, then fetch what active conversations missed.

        Channels are read with `conversations.history`, threads with
        `conversations.replies`, because history never returns thread replies.
        One scan ingests at most `MAX_CATCHUP_MESSAGES`, which keeps it inside
        the processed-event ledger. Every message read moves its position,
        whatever became of it, so the next scan continues past the cap.
        """
        await self._replay_failed_events()
        targets = self._catchup_targets()
        budget = MAX_CATCHUP_MESSAGES
        for index, (channel, thread_ts, last_ts) in enumerate(targets):
            messages = await self._fetch_missed(channel, thread_ts, last_ts, budget)
            if not messages:
                continue
            where = f"{channel}/{thread_ts}" if thread_ts else channel
            logger.info("catch-up: %d new messages in %s", len(messages), where)
            if len(messages) > budget:
                logger.warning(
                    "catch-up: cap of %d messages reached; %d message(s) left in %s and %d conversation(s) not scanned until the next catch-up",
                    MAX_CATCHUP_MESSAGES,
                    len(messages) - budget,
                    where,
                    len(targets) - index - 1,
                )
                await self._ingest_missed(channel, thread_ts, messages[:budget])
                return
            budget -= len(messages)
            await self._ingest_missed(channel, thread_ts, messages)

    def _catchup_targets(self) -> list[tuple[str, str, str]]:
        """Positions inside the restore window, as (channel, thread_ts, ts).

        The window is the one startup restore uses. Positions outside it are
        dropped from memory too, so the maps cannot grow for the life of the
        process.
        """
        cutoff = time.time() - DEFAULT_MAX_AGE_SECONDS
        targets: list[tuple[str, str, str]] = []
        for channel, last_ts in list(self._active_channels.items()):
            if (_event_time(last_ts) or 0) < cutoff:
                del self._active_channels[channel]
                continue
            targets.append((channel, "", last_ts))
        for key, last_ts in list(self._active_threads.items()):
            if (_event_time(last_ts) or 0) < cutoff:
                del self._active_threads[key]
                continue
            targets.append((key[0], key[1], last_ts))
        return targets

    async def _fetch_missed(
        self, channel: str, thread_ts: str, last_ts: str, budget: int
    ) -> list[dict]:
        """Messages after `last_ts` in one channel or thread, oldest first.

        Paging stops once more than `budget` messages are held: the rest is past
        the cap anyway. Both calls give the oldest page first when only `oldest`
        is set (history lists each page newest first), so what is kept is the
        oldest, and the position never passes a message nobody read.
        """
        messages: list[dict] = []
        cursor = ""
        while True:
            page = {"cursor": cursor} if cursor else {}
            try:
                if thread_ts:
                    resp = await self._app.client.conversations_replies(
                        channel=channel,
                        ts=thread_ts,
                        oldest=last_ts,
                        inclusive=False,
                        limit=CATCHUP_PAGE_SIZE,
                        **page,
                    )
                else:
                    resp = await self._app.client.conversations_history(
                        channel=channel,
                        oldest=last_ts,
                        inclusive=False,
                        limit=CATCHUP_PAGE_SIZE,
                        **page,
                    )
            except Exception as exc:
                logger.warning(
                    "catch-up: failed to fetch %s for %s: %s",
                    "replies" if thread_ts else "history",
                    f"{channel}/{thread_ts}" if thread_ts else channel,
                    exc,
                )
                break
            # Slack returns the thread root on every replies page.
            messages.extend(
                msg for msg in resp.get("messages", []) if msg.get("ts") != thread_ts
            )
            cursor = (resp.get("response_metadata") or {}).get("next_cursor", "")
            if not cursor or len(messages) > budget:
                break
        return sorted(messages, key=lambda msg: _event_time(msg.get("ts", "")) or 0)

    async def _ingest_missed(
        self, channel: str, thread_ts: str, messages: list[dict]
    ) -> None:
        """Ingest one conversation's missed messages, then move its position.

        The position moves past every message read: one that ran, was skipped,
        was gated, or raised. A raise is already in the failed store, so
        stopping here would only strand the messages after it, and a skip that
        left the position behind was read again by every later scan.
        """
        cached_type = self._channel_types.get(channel, "")
        for msg in messages:
            if "channel" not in msg:
                msg["channel"] = channel
            if "channel_type" not in msg:
                msg["channel_type"] = cached_type
            ts = msg.get("ts", "")
            if self._is_own_post(msg):
                self._skip(False, "catch-up: our own post ts=%s", ts)
            else:
                try:
                    await self._ingest_event(msg, replayed=True)
                except Exception as exc:
                    logger.warning("catch-up: %s/%s raised: %s", channel, ts, exc)
            if _event_time(ts) is not None:
                self._advance_position(
                    channel, thread_ts, ts, msg.get("channel_type", "")
                )

    def _is_own_post(self, msg: dict) -> bool:
        """Whether a message read back by catch-up was posted by this app.

        Catch-up only. Live delivery has Bolt's own self-event filter. Here the
        dedupe ledger and `_our_sent_timestamps` are the only guards, both roll
        over, and a job result posted by the worker's bot token never enters
        this process's ledger at all.
        """
        app_id = msg.get("app_id") or (msg.get("bot_profile") or {}).get("app_id")
        if self._app_id and app_id == self._app_id:
            return True
        return self._is_bot_token and msg.get("user") == self._user_id

    async def _replay_failed_events(self) -> None:
        """Run stored failed events again, oldest first.

        `_ingest_event` counts a repeat failure and drops an event that failed
        after it was marked processed. The store's 24-hour window drops the
        rest. A clean
        return, whether it ran a turn or skipped a duplicate, clears it.
        """
        for event in self._failed_events.pending():
            channel = event.get("channel", "")
            ts = event.get("ts", "")
            try:
                await self._ingest_event(event, replayed=True)
            except Exception as exc:
                logger.warning(
                    "catch-up: replay of failed event %s/%s raised: %s",
                    channel,
                    ts,
                    exc,
                )
                continue
            logger.info("catch-up: replayed failed event %s/%s", channel, ts)
            self._failed_events.discard(channel, ts)

    async def stop(self) -> None:
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._recovery_task
        hello_task = self._hello_task
        if hello_task is not None and not hello_task.done():
            hello_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hello_task
        for session_id in list(self._gate_notices):
            self._cancel_gate_notice(session_id)
        for key in list(self._mention_notices):
            self._cancel_mention_notice(*key)
        if self._handler:
            await self._handler.close_async()

    # --- Sending ---

    async def send(self, chat_id: int, response: Response) -> list[Path] | None:
        route = self._sessions.get(chat_id)
        if not route:
            logger.error("No channel found for session %s", chat_id)
            return []
        channel, thread_ts = route
        if self._in_flight_reply_suppressed.get(chat_id, False):
            logger.info(
                "slack %s/%s => reply omitted for silenced sender",
                channel,
                thread_ts,
            )
            return response.attachments
        logger.info("slack %s/%s => %s", channel, thread_ts, logs.redact(response.body))

        messages = _reply_messages(response.body, response)
        for index, (text, blocks) in enumerate(messages, start=1):
            error = await self._post_reply_part(
                channel,
                thread_ts,
                text,
                blocks,
                index,
                len(messages),
                prompt=response.body,
            )
            if error is None:
                continue
            if error in _FALLBACK_ERRORS:
                return await self._fallback_dm(chat_id, response, channel, error)
            await self._notify_send_failure(
                channel, thread_ts, error, index, len(messages)
            )
            return []
        await self._upload_attachments(channel, thread_ts, response.attachments)
        return response.attachments

    async def _notify_send_failure(
        self, channel: str, thread_ts: str | None, error: str, index: int, total: int
    ) -> None:
        """Tell the user in-thread that the reply did not go out, and why.

        They cannot see the daemon log, and a reply that never arrives reads as
        the agent ignoring them. Naming the code is what makes the failure
        reportable instead of a mystery."""
        where = f" (part {index} of {total})" if total > 1 else ""
        note = f"_(couldn't deliver my reply{where}: `{error}`. Please report this.)_"
        try:
            resp = await self._app.client.chat_postMessage(
                channel=channel, text=note, thread_ts=thread_ts
            )
        except Exception as exc:
            logger.error("send: failed to post the failure notice: %s", exc)
            return
        if resp.get("ok"):
            self._remember_sent_timestamp(resp["ts"])

    async def _post_reply_part(
        self,
        channel: str,
        thread_ts: str | None,
        text: str,
        blocks: list[dict],
        index: int,
        total: int,
        *,
        prompt: str | None = None,
    ) -> str | None:
        """Post one part of a reply. `None` means it landed; anything else is the
        error code, with the part number in the log line so a reply that stops
        half way is diagnosable from the log alone."""
        # Bind every suggestion to the full response before displaying it.
        scoped = any(b.get("type") == "actions" for b in blocks)
        if scoped:
            for block in blocks:
                if block.get("type") == "actions":
                    block["block_id"] = "cotf-menu-" + uuid4().hex
        initial = (
            [b for b in blocks if b.get("type") != "actions"] if scoped else blocks
        )
        try:
            resp = await self._app.client.chat_postMessage(
                channel=channel,
                text=text,
                blocks=initial,
                thread_ts=thread_ts,
                # A reply's links are for the user to click, not for Slack to
                # fetch; an unfurl adds noise and pushes buttons off-screen.
                unfurl_links=False,
                unfurl_media=False,
            )
        except SlackApiError as exc:
            error = exc.response.get("error", "unknown_error")
            logger.error(
                "send: slack api error %s on part %s/%s: %s", error, index, total, exc
            )
            return error
        except Exception as exc:
            # These exceptions often carry an empty str(), so name the class
            # too; "TimeoutError()" is diagnosable where "" was not.
            logger.error(
                "send: failed to post part %s/%s: %s: %r",
                index,
                total,
                type(exc).__name__,
                exc,
            )
            # Not a Slack error code, so it never matches _FALLBACK_ERRORS.
            return "transport_error"

        if resp.get("ok"):
            self._remember_sent_timestamp(resp["ts"])
            if scoped:
                registered = slack_decisions.register(
                    DATA_DIR / "state",
                    self._user_id,
                    channel,
                    thread_ts,
                    resp["ts"],
                    blocks,
                    prompt or text,
                )
                if not registered:
                    return "approval_registration_failed"
                try:
                    updated = await self._app.client.chat_update(
                        channel=channel, ts=resp["ts"], text=text, blocks=blocks
                    )
                    if not updated.get("ok"):
                        return "approval_display_failed"
                except Exception:
                    return "approval_display_failed"
            logger.debug("send: ok ts=%s", resp["ts"])
            return None
        error = resp.get("error", "unknown_error")
        logger.warning(
            "send: slack responded not ok on part %s/%s: %s", index, total, resp
        )
        return error

    async def _upload_attachments(
        self, channel: str, thread_ts: str | None, attachments: list[Path]
    ) -> None:
        """Upload outbox files into the same thread. On a per-file failure, log
        and continue so one bad file doesn't drop the rest, then post one
        in-thread heads-up so the user isn't left guessing. A missing files:write
        scope surfaces here as `missing_scope` and is shown to the user."""
        failures: list[str] = []
        for path in attachments:
            try:
                data = await asyncio.to_thread(read_attachment, path)
                resp = await self._app.client.files_upload_v2(
                    channel=channel,
                    thread_ts=thread_ts,
                    file=data,
                    filename=path.name,
                )
            except SlackApiError as exc:
                code = exc.response.get("error", "unknown_error")
                logger.error("upload: failed to send %s: %s", path.name, code)
                failures.append(f"{path.name} (`{code}`)")
                continue
            except Exception as exc:
                logger.error("upload: failed to send %s: %s", path.name, exc)
                failures.append(path.name)
                continue
            self._record_upload_ts(resp)
            logger.info("uploaded %s to %s", path.name, channel)
        if failures:
            await self._notify_upload_failure(channel, thread_ts, failures)

    async def _notify_upload_failure(
        self, channel: str, thread_ts: str | None, failures: list[str]
    ) -> None:
        """Tell the user in-thread which files couldn't be attached and why,
        since they can't see the daemon log."""
        note = "_(couldn't attach " + ", ".join(failures) + ")_"
        try:
            resp = await self._app.client.chat_postMessage(
                channel=channel, text=note, thread_ts=thread_ts
            )
        except Exception as exc:
            logger.error("upload: failed to post failure notice: %s", exc)
            return
        if resp.get("ok"):
            self._remember_sent_timestamp(resp["ts"])

    def _schedule_reply_limit_warning(
        self,
        session_id: int,
        channel: str,
        thread_ts: str | None,
        sender_id: str,
    ) -> None:
        """Queue the gate notice, held back by `reply_limit_notice_seconds`.

        Deliberately not awaited by the caller: the message is already gated, and
        sitting on the delay inside `_ingest_event` would stall the events behind
        it (`_catchup` ingests serially).

        Each further gated message restarts the wait (debounce), so the quiet gap
        falls after the sender stopped typing instead of in the middle of their
        burst — a notice that lands mid-burst is read on arrival, which is the
        whole failure this delay exists to avoid. `REPLY_LIMIT_NOTICE_MAX_HOLD`
        keeps a fast talker from deferring it forever: the ceiling is set by the
        *first* gated message and survives every reschedule.
        """
        deadline = self._gate_deadlines.setdefault(
            session_id, time.monotonic() + REPLY_LIMIT_NOTICE_MAX_HOLD
        )
        self._drop_gate_task(session_id)
        self._gate_notices[session_id] = asyncio.create_task(
            self._warn_reply_limit_later(
                session_id, channel, thread_ts, sender_id, deadline
            )
        )

    def _drop_gate_task(self, session_id: int) -> None:
        """Cancel a pending notice, leaving its ceiling in place for a reschedule."""
        task = self._gate_notices.pop(session_id, None)
        if task is not None:
            task.cancel()

    def _charge_turn(self, session_id: int) -> None:
        """Count a message as a turn, the moment it is handed to the agent.

        Charged here rather than where the reply posts, which is where it used
        to be. The reply lands when the agent finishes, so the count the gate
        read at ingest was stale by exactly the depth of the queue: with the
        limit at one, a message already running and a second one queued behind
        it both saw a count of zero, and the thread went over budget without the
        gate ever firing.
        """
        self._reply_counts[session_id] = self._reply_counts.get(session_id, 0) + 1

    def _cancel_gate_notice(self, session_id: int) -> list[dict]:
        """Drop a pending notice and forget the thread's ceiling with it.

        Returns the thread's gated events, oldest first, and an empty list when
        there were none, so an async caller can take the lock off and replay
        them. Returning instead of unreacting here keeps this callable from the
        synchronous teardown paths (`stop`, `_forget_session`), where a Slack
        call can hang the loop.
        """
        self._drop_gate_task(session_id)
        self._gate_deadlines.pop(session_id, None)
        return self._gated_msgs.pop(session_id, [])

    async def _clear_gate_lock(self, gated: list[dict]) -> None:
        """Take GATED_EMOJI off a thread's gated messages.

        Only the newest one wears it, because `_mark_gated` moves the mark there
        as each message arrives, so only the newest is asked to give it up.
        """
        if not gated:
            return
        newest = gated[-1]
        await self._unreact(newest["channel"], newest["ts"], GATED_EMOJI)

    async def _mark_gated(self, session_id: int, event: dict) -> None:
        """Lock a gated message, moving the mark off the previous one.

        The whole event is kept, not just its timestamp. The Continue button
        replays these exact messages, and the event carries everything the live
        path had: the text, the files, the forwards, the channel type. Fetching
        the message back from Slack instead was tried and abandoned. Both
        `conversations.history` and `conversations.replies` return the thread's
        parent when asked for one reply (`history` omits replies altogether, and
        `replies` is oldest-first, so a `limit` of one lands on the parent), and
        the fetch bought nothing anyway: this dict is in memory, so a restart
        empties it and the tap can only resume either way.

        The list is oldest-first, which is the order the Continue button drains
        it in. One lock per thread: only the newest gated message wears
        GATED_EMOJI, so a burst leaves one mark, on the message the notice is
        about. Both reaction calls are best-effort -- `_react` and `_unreact`
        already swallow the already-reacted and not-reacted errors.
        """
        backlog = self._gated_msgs.setdefault(session_id, [])
        if any(stored.get("ts") == event.get("ts") for stored in backlog):
            # The same message arriving twice. A gated message returns before the
            # `_processed_ts` bookkeeping, so nothing else stops it: `_catchup`
            # re-reads a channel after a reconnect and hands it back. One entry
            # per message, or the button runs the same one twice.
            logger.debug("slack: gated message %s is already held", event.get("ts"))
            return
        if backlog:
            newest = backlog[-1]
            await self._unreact(newest["channel"], newest["ts"], GATED_EMOJI)
        backlog.append(event)
        if len(backlog) > GATED_MSG_BACKLOG_MAX:
            dropped = backlog.pop(0)
            logger.warning(
                "slack %s/%s: gated backlog over %d, dropped the oldest (%s)",
                event["channel"],
                event.get("thread_ts"),
                GATED_MSG_BACKLOG_MAX,
                dropped.get("ts"),
            )
        await self._react(event["channel"], event["ts"], GATED_EMOJI)

    async def _warn_reply_limit_later(
        self,
        session_id: int,
        channel: str,
        thread_ts: str | None,
        sender_id: str,
        deadline: float,
    ) -> None:
        try:
            hold = min(
                reply_limit_notice_seconds(),
                max(0.0, deadline - time.monotonic()),
            )
            await asyncio.sleep(hold)
        finally:
            # Deregister before posting, not after: while this task is still the
            # thread's notice, the next gated message cancels it, and a cancel
            # landing inside `chat_postMessage` aborts the request with the
            # notice half-sent. Only clean up if this task is still the thread's
            # notice — a debounce cancels us *after* the replacement is stored,
            # and popping blind would throw away that reschedule.
            if self._gate_notices.get(session_id) is asyncio.current_task():
                self._gate_notices.pop(session_id, None)
                self._gate_deadlines.pop(session_id, None)
        await self._warn_reply_limit(channel, thread_ts, sender_id)

    async def _hint_mention_required(
        self, channel: str, thread_ts: str | None, sender_id: str, event: dict
    ) -> None:
        """Say, in a thread the bot is already in, that a channel message without
        a tag is invisible to it.

        Scoped to threads with a live session because those are the ones where
        somebody is talking *to* the bot and the missing tag is a slip. Without
        that check this fires on ordinary channel chatter the bot was never part
        of. Called from inside the channel/group branch, so a DM (where no tag is
        needed) can never reach it.

        Narrowed further to people who have tagged. A thread the bot has been
        pulled into carries other conversations: two people answering each other,
        or another app posting. Those are not addressed to the bot and their
        authors never forgot anything, so nudging them is both wrong and, for an
        app, unreadable. Only an untagged message from somebody who tagged in this
        thread is a plausible slip.

        Everyone who tagged counts. Two people can be mid-conversation with the
        bot in one thread, and both can forget; the one who tagged more recently
        has no better claim to the reminder than the other. So the tagger set only
        grows.

        Each slip is told, not only the first. A reminder that gets used up leaves
        the next slip unanswered in a thread the person believes the bot is
        reading, and that thread just stalls. The delay below is what keeps the
        repeats quiet: a burst of untagged messages still collapses into one.
        That makes the delay the only cap on volume, and the cost is deliberate:
        somebody who tagged and then keeps chatting in the thread untagged is
        told after every pause.

        Posted as an ephemeral message, so only the person who forgot sees it.
        The thread stays clean for everyone else, which matters because this fires
        on a mistake and a public correction reads as the bot telling somebody off
        in front of their colleagues. The cost is real and deliberate: Slack drops
        an ephemeral message unless the recipient is active, and clears it when
        they reload, so the one who forgot *and* walked away never gets it. That
        was the case the delay below was built for. Privacy won.

        Opt-in (`slack.mention_notice_seconds`, off by default) and, when on, held
        for that many seconds rather than posted now. Each further untagged
        message restarts the wait: while they are still typing they are also
        still watching, and a notice read on arrival is one they never register.
        While it is off nothing is scheduled and no per-thread state is recorded. A tagged message cancels it outright -- somebody who got
        it right does not need telling -- so this only reaches the person who
        forgot *and* walked away, which is exactly who comes back to an unread
        thread.
        """
        delay = mention_notice_seconds()
        if delay <= 0:
            return
        session_id = _session_key(channel, thread_ts)
        if session_id not in self._sessions:
            return
        if sender_id not in self._mention_taggers.get(session_id, frozenset()):
            logger.debug(
                "mention notice: %s did not tag in %s/%s, staying quiet",
                sender_id,
                channel,
                thread_ts,
            )
            return
        self._hold_untagged(session_id, sender_id, event)
        self._cancel_mention_notice(session_id, sender_id)
        self._mention_notices[(session_id, sender_id)] = asyncio.create_task(
            self._notice_mention_later(session_id, channel, thread_ts, sender_id, delay)
        )

    def _hold_untagged(self, session_id: int, user: str, event: dict) -> None:
        """Keep an untagged message so the notice's button can replay it.

        Deduplicated by `ts` for the reason `_mark_gated` gives: a skipped message
        is never marked processed, so `_catchup` can hand it back after a
        reconnect, and one entry per message stops the button running it twice.
        """
        backlog = self._untagged_msgs.setdefault((session_id, user), [])
        if any(stored.get("ts") == event.get("ts") for stored in backlog):
            logger.debug("slack: untagged message %s is already held", event.get("ts"))
            return
        backlog.append(event)
        if len(backlog) > GATED_MSG_BACKLOG_MAX:
            dropped = backlog.pop(0)
            logger.warning(
                "slack %s/%s: untagged backlog over %d, dropped the oldest (%s)",
                event.get("channel"),
                event.get("thread_ts"),
                GATED_MSG_BACKLOG_MAX,
                dropped.get("ts"),
            )

    def _cancel_mention_notice(self, session_id: int, user: str) -> None:
        """Drop one person's notice in one thread, if it has not fired yet."""
        task = self._mention_notices.pop((session_id, user), None)
        if task is not None:
            task.cancel()

    def _cancel_thread_mention_notices(self, session_id: int) -> None:
        """Drop every pending notice in a thread, whoever each was for. For the
        cases where the thread itself is going away, not a correction by one
        person."""
        for key in [key for key in self._mention_notices if key[0] == session_id]:
            self._cancel_mention_notice(*key)

    async def _notice_mention_later(
        self,
        session_id: int,
        channel: str,
        thread_ts: str | None,
        sender_id: str,
        delay: float,
    ) -> None:
        # Read at schedule time and carried in, so switching the notice off does
        # not leave a task that wakes minutes later and posts anyway.
        try:
            await asyncio.sleep(delay)
        finally:
            # Deregister before posting, for the same reason the gate notice
            # does: a cancel landing inside `chat_postMessage` aborts a half-sent
            # request. Only if this task is still this person's notice — a restart
            # cancels us *after* the replacement is stored.
            key = (session_id, sender_id)
            if self._mention_notices.get(key) is asyncio.current_task():
                self._mention_notices.pop(key, None)
        logger.info("slack %s/%s: told the thread it needs a tag", channel, thread_ts)
        # The leading `<@sender_id>` is cosmetic here, unlike on the other notices
        # where it turns a thread reply into a notification: an ephemeral message
        # has no `ts` and never enters channel history, so nothing can ping. It
        # stays because it renders as a normal mention and marks at a glance who
        # the bot is answering.
        note = (
            f"<@{sender_id}> I only see messages in a channel that tag me. "
            f"Add <@{self._user_id}> and I'll pick it up."
        )
        await self._post_ephemeral_notice(
            channel,
            thread_ts,
            sender_id,
            note,
            blocks=_mention_notice_blocks(note, channel, thread_ts),
        )

    async def _warn_reply_limit(
        self, channel: str, thread_ts: str | None, sender_id: str = ""
    ) -> None:
        """Tell the sender the thread hit the reply soft-limit, and offer a way out.

        Posted as an ephemeral message, so the thread is not notified: a thread
        reply reaches every participant, and the budget belongs to one person.
        The cost is deliberate. An ephemeral message does not badge and does not
        reach somebody who has left the thread, so a sender who walked away
        learns nothing. The lock reaction on the gated message is the only trace
        left in the thread.

        A trusted bot has no user id, so it has no recipient for an ephemeral.
        That case keeps the thread notice, and is the one path that still
        notifies the thread.
        """
        who = f"<@{sender_id}> " if sender_id else ""
        note = (
            f"{who}Hit the {reply_soft_limit()}-message limit for this thread. "
            f"Reply `{CONTINUE_COMMAND}` to keep going, or "
            f"`{CONTINUE_COMMAND} <your next message>` to continue and ask in one go."
        )
        if not sender_id:
            await self._post_notice(channel, thread_ts, note)
            return
        await self._post_ephemeral_notice(
            channel,
            thread_ts,
            sender_id,
            note,
            blocks=_reply_limit_blocks(note, channel, thread_ts),
        )

    async def _anchor_run(
        self, channel: str, thread_ts: str | None, label: str
    ) -> str | None:
        """Return the thread a command/picker run should live in.

        A message shortcut already carries a thread, so reuse it. A slash
        command / bare picker has none, so post a real anchor message and thread
        the run under it — that both contains the run and gives the progress
        status a thread to attach to (setStatus is thread-scoped). Falls back to
        channel-root (no status) if the anchor post fails.
        """
        if thread_ts:
            return thread_ts
        return await self._post_anchor(channel, label)

    async def _post_anchor(self, channel: str, text: str) -> str | None:
        try:
            resp = await self._app.client.chat_postMessage(channel=channel, text=text)
        except Exception as exc:
            logger.error("anchor: failed to post %r: %s", text, exc)
            return None
        if resp.get("ok"):
            ts = resp["ts"]
            self._remember_sent_timestamp(ts)
            return ts
        return None

    def _read_unfinished_jobs(self) -> list[QueueRow]:
        """What is queued or running, or [] if the queue cannot say.

        A listing is a courtesy: the queue lives on a filesystem (or, for
        another adapter, across a network) that a chat turn has no business
        failing over, so a read error degrades to "nothing to show" and is
        logged. The limit is asked for before filtering, so a busy queue can
        still fill a channel's page.
        """
        if self._job_queue is None:
            return []
        try:
            return self._job_queue.list_unfinished(JOB_LIST_LIMIT * 4)
        except Exception as exc:
            logger.warning("slack: could not read the job queue: %s", exc)
            return []

    async def _post_notice(
        self, channel: str, thread_ts: str | None, text: str
    ) -> None:
        """Post a short notice into the thread.

        Control-command acknowledgements, and the gate notice when its sender is
        a trusted bot with no user id to address an ephemeral message to.

        Records the ts so a user-token deploy doesn't re-ingest our own notice
        as an inbound message (same echo guard as send/_warn_reply_limit)."""
        try:
            resp = await self._app.client.chat_postMessage(
                channel=channel, text=text, thread_ts=thread_ts
            )
        except Exception as exc:
            logger.error("post_notice: failed to post %r: %s", text, exc)
            return
        if resp.get("ok"):
            self._remember_sent_timestamp(resp["ts"])

    async def _post_ephemeral_notice(
        self,
        channel: str,
        thread_ts: str | None,
        user: str,
        text: str,
        blocks: list[dict] | None = None,
    ) -> None:
        """Post a notice only `user` can see.

        No echo-guard bookkeeping, unlike `_post_notice`: an ephemeral message has
        no `ts` to record and Slack never delivers it back as an inbound event, so
        there is nothing a user-token deploy could re-ingest.

        `text` is required even when `blocks` carries the real content: it is what
        a client that cannot render blocks shows, and what a screen reader reads.
        """
        try:
            await self._app.client.chat_postEphemeral(
                channel=channel,
                user=user,
                text=text,
                blocks=blocks,
                thread_ts=thread_ts,
            )
        except Exception as exc:
            logger.error("post_ephemeral_notice: failed to post %r: %s", text, exc)

    async def send_progress(self, chat_id: int, text: str) -> None:
        """Append one chunk of the turn's progress to its message in the thread.

        The first call posts the message and later calls edit it with everything
        it already held plus the new chunk, so a long turn leaves behind a
        timeline of itself rather than a snapshot of its last moment or one
        message per gap. A chunk that no longer fits starts a new message and
        carries only itself, and so does an edit that fails (the message is gone,
        or Slack refuses the edit). Later calls append to the newest message.

        Its own `chat_postMessage` rather than `send()`, for two reasons that are
        both about not spending the user's allowance: a progress line is a context
        block, not a reply with a stats footer; and `send` is the tail of a turn,
        so routing progress through it would put narration and the answer on the
        same path for no gain. The budget is charged at dispatch instead, where a
        message becomes a turn, and a progress line is not one.

        DMs and group DMs only. That exemption from the reply budget is exactly why
        — in a channel, nothing at all would cap how much narration a heavy turn
        pushes at people who are not in the conversation.

        Records the ts for the same reason every other post here does — under a
        user token our own message comes back as an event, and `_catchup` re-reads
        it after a reconnect without passing Bolt's self-event filter at all.
        """
        route = self._sessions.get(chat_id)
        if not route:
            logger.debug("progress: no channel for session %s", chat_id)
            return
        channel, thread_ts = route
        if self._in_flight_reply_suppressed.get(chat_id, False):
            logger.debug("progress: omitted for silenced sender in %s", channel)
            return
        # Async and last of the three guards, so a cheap sync check never pays for
        # a lookup. `_channel_type` is cache-first and returns "" when
        # conversations_info fails — "" is not in the set, so a failed lookup
        # means no post. Fail-closed on purpose: a missed progress line costs one
        # silent turn, a wrong one puts narration in a team channel.
        if await self._channel_type(channel) not in _INTERIM_CHANNEL_TYPES:
            logger.debug("progress: omitted outside a DM/group DM in %s", channel)
            return
        logger.info("slack %s/%s ~> %s", channel, thread_ts, logs.redact(text))
        chunk = _fit_progress_chunk(f"{INTERIM_PREFIX} {to_mrkdwn(text)}")
        messages = self._progress_messages.get(chat_id)
        if messages:
            edit_channel, edit_ts, body = messages[-1]
            grown = f"{body}\n{chunk}"
            if not _progress_fits(grown):
                logger.info("progress: message is full, starting a new one")
            else:
                try:
                    await self._app.client.chat_update(
                        channel=edit_channel,
                        ts=edit_ts,
                        text=grown,
                        blocks=_progress_blocks(grown),
                    )
                    messages[-1] = (edit_channel, edit_ts, grown)
                    return
                except Exception as exc:
                    logger.warning(
                        "progress: could not edit %s, posting a new message: %s",
                        edit_ts,
                        exc,
                    )
        try:
            resp = await self._app.client.chat_postMessage(
                channel=channel,
                text=chunk,
                blocks=_progress_blocks(chunk),
                thread_ts=thread_ts,
            )
        except Exception as exc:
            logger.error("progress: failed to post: %s", exc)
            return
        if resp.get("ok"):
            self._remember_sent_timestamp(resp["ts"])
            self._progress_messages.setdefault(chat_id, []).append(
                (channel, resp["ts"], chunk)
            )

    async def end_progress(self, chat_id: int, *, succeeded: bool) -> None:
        """Forget the turn's progress messages, and leave them in the thread.

        Kept whatever the outcome, `succeeded` included. They were deleted on a
        successful turn while each one was a snapshot of the turn's last moment,
        which the reply then said better. They are now a timeline of how the turn
        reached that reply — which tools ran, what was retried, where a long turn
        spent its time — and the reply says none of that. Deleting it would throw
        away the only record anybody outside the host can read.

        With `slack.progress_end_label` on, the newest message also gets a last
        line saying how the turn ended. Without it, a timeline whose last line is
        "Running for" reads as a turn that is still running.
        """
        messages = self._progress_messages.pop(chat_id, None)
        if not messages:
            return
        if settings.get("SLACK_PROGRESS_END_LABEL").strip().lower() not in _TRUTHY:
            return
        channel, ts, body = messages[-1]
        label = "✓ Completed" if succeeded else "■ Stopped"
        closed = f"{body}\n{label}"
        if not _progress_fits(closed):
            logger.info("progress: message is full, leaving %s without a label", ts)
            return
        try:
            await self._app.client.chat_update(
                channel=channel, ts=ts, text=closed, blocks=_progress_blocks(closed)
            )
        except Exception as exc:
            logger.warning("progress: could not label %s: %s", ts, exc)

    def _record_upload_ts(self, resp: AsyncSlackResponse) -> None:
        """Record the ts of file-share messages we just posted so our own upload
        isn't re-ingested as an inbound message."""
        for f in resp.get("files") or []:
            for visibility in (f.get("shares") or {}).values():
                for share_list in visibility.values():
                    for share in share_list:
                        ts = share.get("ts")
                        if ts:
                            self._remember_sent_timestamp(ts)

    async def send_typing(self, chat_id: int) -> None:
        """Live progress tick. The orchestrator calls this every ~4s while a
        turn runs; repurpose it to refresh the bot status with a rotating verb
        and elapsed seconds, so a long turn visibly stays alive."""
        start = self._status_started.get(chat_id)
        seq = self._status_verbs.get(chat_id)
        if start is None or not seq:
            return
        elapsed = int(time.monotonic() - start)
        verb = seq[(elapsed // STATUS_VERB_ROTATE_SECS) % len(seq)]
        await self._set_status(chat_id, f"is {verb}… ({elapsed}s)")

    async def notify_queued(self, chat_id: int, position: int) -> None:
        """React with hourglass on the most recently ingested message."""
        pending = self._pending_msg.get(chat_id)
        if not pending:
            logger.debug("notify_queued: no pending msg for chat_id=%s", chat_id)
            return
        channel, ts = pending[-1]
        await self._react(channel, ts, QUEUED_EMOJI)

    async def retire_failed_turn(self, chat_id: int, route: dict) -> None:
        """Do not let an early intake failure consume the next message's marker."""
        channel, message_ts = route.get("channel"), route.get("message_ts")
        if not isinstance(channel, str) or not isinstance(message_ts, str):
            return
        target = (channel, message_ts)
        pending = self._pending_msg.get(chat_id)
        suppressed = self._pending_reply_suppressed.get(chat_id)
        if pending:
            while target in pending:
                index = pending.index(target)
                del pending[index]
                if suppressed is not None and index < len(suppressed):
                    del suppressed[index]
        if self._in_flight.get(chat_id) == target:
            await self.notify_complete(chat_id)
            return
        # A retired message never starts, so nothing else clears its waiting marks.
        await self._unreact(channel, message_ts, QUEUED_EMOJI)
        await self._unreact(channel, message_ts, INTERRUPTED_EMOJI)

    async def notify_nudge(self, chat_id: int, source: SourceEvent | None) -> None:
        """Post a fixed notice in the parked turn's own thread, never its text.

        A turn with no source event (a suggestion tap, a gated or untagged
        replay, a journal entry from before source events) still gets the
        notice, in the thread the journal restored, but without a link.
        """
        target = self._nudge_target(chat_id, source)
        if target is None:
            return
        channel, thread = target
        body = nudge_notice()
        link = await self._original_link(source) if source is not None else None
        if link:
            body += f" <{link}|Original request>"
        # Do not fall back to another conversation if the thread is unavailable.
        receipt = await self._app.client.chat_postMessage(
            channel=channel,
            thread_ts=thread,
            text=body,
            unfurl_links=False,
            unfurl_media=False,
        )
        self._remember_sent_timestamp(receipt["ts"])

    def _nudge_target(
        self, chat_id: int, source: SourceEvent | None
    ) -> tuple[str, str] | None:
        """The (channel, thread) a parked-turn notice may go to, or None.

        The restored session must hash back to this chat, so a corrupt or
        swapped journal route cannot aim the notice at another conversation.
        A source event must name that same thread. Silent and blocked senders
        get nothing, because a notice is a reply they did not ask for.
        """
        route = self._sessions.get(chat_id)
        if route is None:
            return None
        channel, thread = route
        if (
            not isinstance(thread, str)
            or not re.fullmatch(r"[CDG][A-Z0-9]+", channel)
            or not re.fullmatch(r"[0-9]+\.[0-9]+", thread)
            or _session_key(channel, thread) != chat_id
        ):
            return None
        if source is None:
            senders = {self._session_sender_ids.get(chat_id, "")}
        elif (
            source.platform != "slack"
            or not (source.user or source.bot_id)
            or (source.channel_id, source.thread_ts) != route
            or not re.fullmatch(r"[0-9]+\.[0-9]+", source.ts)
        ):
            return None
        else:
            senders = {source.user, source.bot_id}
        if (senders - {""}) & (self._silent_sender_ids | self._blocked_senders):
            return None
        return channel, thread

    async def _original_link(self, source: SourceEvent) -> str | None:
        """A permalink to the message that asked, only if it is exactly that."""
        try:
            result = await self._app.client.chat_getPermalink(
                channel=source.channel_id, message_ts=source.ts
            )
            link = result.get("permalink")
        except Exception:
            # A failed lookup must never put the exception or prompt in Slack.
            logger.warning("slack: no permalink for a parked turn's source message")
            return None
        channel, thread = source.channel_id, source.thread_ts
        stamp = source.ts.replace(".", "")
        if isinstance(link, str) and re.fullmatch(
            rf"https://[a-z0-9-]+\.slack\.com/archives/{channel}/p{stamp}"
            rf"(?:\?thread_ts={re.escape(thread)}&cid={channel})?",
            link,
        ):
            return link
        return None

    async def notify_interrupted(
        self, chat_id: int, *, running: bool, queued: int
    ) -> None:
        """Mark the affected messages as interrupted, and say nothing.

        A stop no longer costs anybody an answer: every pending turn is journaled
        and resumes on the next start. So prose here would be the daemon narrating
        its own lifecycle, and it would do it once per stop -- twice if you press
        `r`, which is a stop and a start.

        The reaction says it in the vocabulary this thread already speaks, with its
        own glyph: `QUEUED_EMOJI` already means "waiting behind other work", so
        reusing it here would make a restart indistinguishable from a queue. The
        resume clears this one and moves the message to `RUNNING_EMOJI` by itself.

        A turn with no message behind it (a slash command, the picker) has nothing
        to react to, and falls back to the base class's line.
        """
        targets: list[tuple[str, str]] = []
        in_flight = self._in_flight.get(chat_id)
        if in_flight is not None:
            targets.append(in_flight)
        targets.extend(self._pending_msg.get(chat_id) or ())
        if not targets:
            await super().notify_interrupted(chat_id, running=running, queued=queued)
            return
        for channel, ts in targets:
            await self._unreact(channel, ts, RUNNING_EMOJI)
            await self._react(channel, ts, INTERRUPTED_EMOJI)

    async def notify_unmarked_start(self, chat_id: int) -> None:
        """Start the live status, then (for message-driven turns) flip the
        hourglass reaction to eyes.

        The status runs for every path: slash commands and picker runs have no
        pending reaction message but still get a status via their session's
        thread, so it must not sit behind the pending-msg guard.
        """
        self._status_started[chat_id] = time.monotonic()
        # Shuffle the verb order once here; ticks walk it by elapsed time.
        seq = [v.lower() for v in random.sample(SPINNER_VERBS, len(SPINNER_VERBS))]
        self._status_verbs[chat_id] = seq
        await self._set_status(chat_id, f"is {seq[0]}…")

    async def notify_start(self, chat_id: int) -> None:
        await self.notify_unmarked_start(chat_id)
        pending = self._pending_msg.get(chat_id)
        if not pending:
            # Warning, not debug: a slash command and the skill picker reach here
            # with nothing to react to by design, but so does a typed message
            # whose entry another turn already took. The two are indistinguishable
            # from here, and only the second one costs somebody their :eyes:. At
            # debug it left no trace at all, which is what made a dropped
            # reaction impossible to tell from a Slack API failure.
            logger.warning(
                "notify_start: no pending reaction msg for chat_id=%s", chat_id
            )
            return
        channel, ts = pending.popleft()
        suppressed_queue = self._pending_reply_suppressed.get(chat_id)
        suppress_reply = suppressed_queue.popleft() if suppressed_queue else False
        if suppressed_queue is not None and not suppressed_queue:
            self._pending_reply_suppressed.pop(chat_id, None)
        # Both waiting marks, because a turn reaching here may have been queued
        # behind other work, interrupted by a restart, or both in either order.
        await self._unreact(channel, ts, QUEUED_EMOJI)
        await self._unreact(channel, ts, INTERRUPTED_EMOJI)
        await self._react(channel, ts, RUNNING_EMOJI)
        self._in_flight[chat_id] = (channel, ts)
        self._in_flight_reply_suppressed[chat_id] = suppress_reply

    async def notify_complete(self, chat_id: int) -> None:
        """Remove :eyes: from the in-flight message and clear the status."""
        self._status_started.pop(chat_id, None)
        self._status_verbs.pop(chat_id, None)
        await self._set_status(chat_id, "")
        in_flight = self._in_flight.pop(chat_id, None)
        self._in_flight_reply_suppressed.pop(chat_id, None)
        if not in_flight:
            logger.debug("notify_complete: no in-flight msg for chat_id=%s", chat_id)
            return
        channel, ts = in_flight
        await self._unreact(channel, ts, RUNNING_EMOJI)

    # --- Helpers ---

    async def _react(self, channel: str, timestamp: str, emoji: str) -> None:
        try:
            await self._app.client.reactions_add(
                channel=channel, timestamp=timestamp, name=emoji
            )
        except Exception as exc:
            # `already_reacted` is the normal case for a resumed turn: the eyes a
            # force-killed daemon left behind are still on the message. Logged at
            # debug so the recovery path is not noisy about working correctly.
            if "already_reacted" in str(exc):
                logger.debug("react: :%s: already on %s", emoji, timestamp)
                return
            logger.warning("react: failed to add :%s: to %s: %s", emoji, timestamp, exc)

    async def _unreact(self, channel: str, timestamp: str, emoji: str) -> None:
        """Remove a reaction. Silently ignores 'no_reaction' (it wasn't there)."""
        try:
            await self._app.client.reactions_remove(
                channel=channel, timestamp=timestamp, name=emoji
            )
        except Exception as exc:
            if "no_reaction" not in str(exc):
                logger.warning(
                    "unreact: failed to remove :%s: from %s: %s", emoji, timestamp, exc
                )

    async def _set_status(self, chat_id: int, status: str) -> None:
        """Bot-only 'is thinking…' indicator via assistant.threads.setStatus.

        No-op under a user token (the method is bot-only) and when the session
        has no thread to attach to. Guarded: if Slack rejects it (e.g. the
        thread isn't an assistant thread), it degrades silently to the emoji
        reaction that's already shown. Pass "" to clear.
        """
        if not self._is_bot_token:
            return
        route = self._sessions.get(chat_id)
        if not route:
            return
        channel, thread_ts = route
        if not thread_ts:
            return
        try:
            await self._app.client.assistant_threads_setStatus(
                channel_id=channel, thread_ts=thread_ts, status=status
            )
        except Exception as exc:
            logger.warning(
                "set_status: %r not applied (%s/%s): %s",
                status,
                channel,
                thread_ts,
                exc,
            )

    async def _open_dm_channel(self, user_id: str) -> str | None:
        """Resolve a user_id to their IM channel id. Cached after first call."""
        cached = self._dm_channels.get(user_id)
        if cached:
            return cached
        try:
            dm = await self._app.client.conversations_open(users=user_id)
        except Exception as exc:
            logger.error("open_dm: cannot open DM with %s: %s", user_id, exc)
            return None
        channel_id = dm["channel"]["id"]
        self._dm_channels[user_id] = channel_id
        return channel_id

    async def _fallback_dm(
        self, chat_id: int, response: Response, channel: str, error: str
    ) -> list[Path]:
        """Deliver a response via DM when the original channel post fails.
        Returns the attachments actually handed off (empty if the DM failed)."""
        sender_id = self._session_sender_ids.get(chat_id)
        if not sender_id:
            logger.warning(
                "fallback_dm: no sender_id for session %s, response lost", chat_id
            )
            return []
        dm_channel = await self._open_dm_channel(sender_id)
        if not dm_channel:
            return []

        prefix = (
            f"_(I couldn't post my reply in <#{channel}>: `{error}`. "
            f"Here it is via DM instead.)_\n\n"
        )
        body = prefix + response.body
        for text, blocks in _reply_messages(body, response):
            # A fallback DM has a different audience and no approval context.
            blocks = [b for b in blocks if b.get("type") != "actions"]
            try:
                resp = await self._app.client.chat_postMessage(
                    channel=dm_channel,
                    text=text,
                    blocks=blocks,
                    unfurl_links=False,
                    unfurl_media=False,
                )
            except Exception as exc:
                logger.error("fallback_dm: DM to %s failed: %s", sender_id, exc)
                return []
            if not resp.get("ok"):
                logger.error("fallback_dm: DM post failed for %s: %s", sender_id, resp)
                return []
            self._remember_sent_timestamp(resp["ts"])
        await self._upload_attachments(dm_channel, None, response.attachments)
        logger.info(
            "fallback_dm: delivered response to %s for session %s", sender_id, chat_id
        )
        return response.attachments

    def _workspace_path(self, session_id: int) -> Path:
        return workspace_path(self.workspace_name(session_id), DATA_DIR)

    async def _save_files(self, session_id: int, files: list[dict]) -> list[str]:
        """Download Slack files into the workspace's `inbox/`. Returns
        '[File saved: inbox/name]' lines, relative to the workspace, which is
        the agent's cwd. Every thread of the conversation shares the inbox, so
        a name already taken gets a numeric suffix (`agent.inbox_path`).
        """
        workspace = self._workspace_path(session_id)
        token: str = self._app.client.token or ""
        lines: list[str] = []
        for f in files:
            url = f.get("url_private_download")
            name = f.get("name") or f"file_{f.get('id', 'unknown')}"
            if not url:
                logger.warning("file %s has no url_private_download, skipping", name)
                continue
            dest = inbox_path(workspace, name)
            try:
                await self._download_file(url, dest, token)
                lines.append(f"[File saved: {dest.relative_to(workspace)}]")
                logger.info("saved file %s for session %s", dest.name, session_id)
            except Exception as exc:
                logger.warning("failed to download file %s: %s", name, exc)
        return lines

    @staticmethod
    async def _download_file(url: str, dest: Path, token: str) -> None:
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            aiohttp.ClientSession() as session,
            session.get(url, headers=headers, allow_redirects=True) as resp,
        ):
            resp.raise_for_status()
            content_type = resp.content_type or ""
            if content_type.startswith("text/html"):
                raise RuntimeError(
                    f"got HTML instead of file data (likely auth issue): {url}"
                )
            # aiohttp's read(n) returns whatever is buffered, not n bytes, so a
            # single call truncates any body larger than one chunk. Drain the
            # stream and bound the total instead.
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(_DOWNLOAD_CHUNK):
                total += len(chunk)
                if total > MAX_ATTACHMENT_BYTES:
                    raise ValueError(
                        f"download exceeds {MAX_ATTACHMENT_BYTES} bytes: {dest.name}"
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data:
                raise RuntimeError(f"empty response body: {url}")
            write_attachment(dest, data)
            logger.debug(
                "downloaded %s: %d bytes, content-type=%s",
                dest.name,
                len(data),
                content_type,
            )

    async def _resolve_message_author(self, msg: dict) -> str:
        """Best-effort author display name for a thread-replay message."""
        user_id = msg.get("user")
        if user_id:
            return await self._resolve_sender(user_id)
        return msg.get("username") or msg.get("bot_id") or "unknown"

    async def _fetch_thread_context(
        self, channel: str, thread_ts: str, current_ts: str
    ) -> str:
        """Fetch prior messages in this thread and render them as a context block.

        Called only on the first time the bot sees this session_id when the
        triggering message is a reply in an existing thread. Skips the current
        message itself and degrades to an empty string on API failure.
        """
        try:
            resp = await self._app.client.conversations_replies(
                channel=channel, ts=thread_ts, limit=50
            )
        except Exception as exc:
            logger.warning(
                "thread-context: conversations.replies failed for %s/%s: %s",
                channel,
                thread_ts,
                exc,
            )
            return ""

        messages = resp.get("messages") or []
        if not messages:
            return ""

        lines: list[str] = ["<thread_context>"]
        rendered = 0
        for msg in messages:
            msg_ts = msg.get("ts", "")
            if msg_ts == current_ts:
                continue
            author = await self._resolve_message_author(msg)
            body_parts: list[str] = []
            body = msg.get("text") or ""
            if body:
                body_parts.append(body)
            extra = _flatten_primary_content(msg)
            if extra:
                body_parts.append(extra)
            body_text = "\n".join(body_parts).strip()
            if not body_text:
                continue
            lines.append(
                f'  <message author="{author}" ts="{msg_ts}">{body_text}</message>'
            )
            rendered += 1
        if rendered == 0:
            return ""
        lines.append("</thread_context>")
        logger.info(
            "thread-context: included %d prior messages for %s/%s",
            rendered,
            channel,
            thread_ts,
        )
        return "\n".join(lines)

    async def _resolve_sender(self, user_id: str) -> str:
        """Look up Slack user ID to display name. Cached on success only."""
        if user_id not in self._user_name_cache:
            try:
                info = await self._app.client.users_info(user=user_id)
                self._user_name_cache[user_id] = info["user"]["name"]
            except Exception as exc:
                logger.warning("Failed to resolve Slack user %s: %s", user_id, exc)
                return user_id
        return self._user_name_cache[user_id]

    async def _identify_session(
        self,
        session_id: int,
        event: dict,
        channel: str,
        channel_type: str,
        thread_ts: str,
        bot_id: str,
        is_trusted_bot: bool,
    ) -> str:
        """Resolve and cache this session's sender + workspace name. Returns the
        sender.

        `workspace_name()` reads `_workspace_names`, which only
        `_resolve_session_metadata` fills in — so anything that needs the
        workspace has to come through here first. A control prefix that answers
        without it gets `slack/<session_key>`, a directory no session was ever
        created under, which is how `$compact` came to report "no session yet" on
        threads days deep in conversation.
        """
        if is_trusted_bot:
            sender = event.get("username") or bot_id or "bot"
        else:
            sender = await self._resolve_sender(event.get("user", "unknown"))
        self._sender_names[session_id] = sender
        await self._resolve_session_metadata(
            session_id,
            sender,
            event.get("user") or bot_id,
            channel,
            channel_type,
            thread_ts,
        )
        return sender

    async def _resolve_session_metadata(
        self,
        session_id: int,
        sender: str,
        sender_id: str | None,
        channel: str,
        channel_type: str,
        thread_ts: str,
    ) -> None:
        """Fill in the workspace, the legacy workspace, and the context.

        The workspace is the conversation's directory, keyed on a platform id: a
        DM on the sender's user id, a group DM or channel on its channel id. Ids
        rather than names because a name changes under a rename and the
        directory must not, and because a display name is somebody else's string
        to put in a path. Every thread of the conversation shares it, so the
        thread key (`_thread_keys`) is what still tells one thread's files apart.

        The legacy name is the per-thread directory this same thread was given
        before workspaces were shared, computed the way it was then so the
        orchestrator can find and fold it. `sender_id` is passed in rather than
        read from `_session_sender_ids`, which the message path fills in only
        after this runs.
        """
        if session_id in self._workspace_names:
            return

        # The whole thread_ts, fraction included, with the dot swapped for a
        # dash so it reads as one path segment. Truncating to the integer
        # second used to look tidier and silently collided: `_session_key`
        # hashes the full ts, so two messages in the same second are two
        # separate sessions, and both landed on one thread directory —
        # `_save_files` overwriting or cross-reading the other conversation's
        # attachments. Slack emits sub-second duplicates often enough for this
        # to be routine.
        short_ts = thread_ts.replace(".", "-") if thread_ts else "root"
        self._thread_keys[session_id] = short_ts

        if channel_type == "im":
            self._workspace_names[session_id] = f"dm/{sender_id or channel}"
            self._legacy_workspace_names[session_id] = f"dm-{sender}-{short_ts}"
            self._channel_contexts[session_id] = "dm (private)"
            self._channel_names[session_id] = ""
            return

        try:
            info = await self._app.client.conversations_info(channel=channel)
            ch = info["channel"]
            name = ch["name"]
        except Exception as exc:
            logger.warning("Failed to resolve channel %s: %s", channel, exc)
            self._workspace_names[session_id] = f"channel/{channel}"
            self._legacy_workspace_names[session_id] = f"{channel}-{short_ts}"
            self._channel_contexts[session_id] = f"channel:{channel}"
            # Still a channel, just an unnamed one: the id is the only key a
            # persona can match, and falling through to the DM branch would key it
            # on the sender instead.
            self._channel_names[session_id] = channel
            return

        self._legacy_workspace_names[session_id] = f"{name}-{short_ts}"
        if ch.get("is_mpim"):
            members = await self._resolve_mpim_members(channel)
            self._workspace_names[session_id] = f"mpim/{channel}"
            context = f"group-dm (private)\nParticipants: {', '.join(members)}"
            self._channel_contexts[session_id] = context
            self._channel_names[session_id] = ""
        else:
            self._channel_names[session_id] = name
            visibility = "private" if ch.get("is_private") else "public"
            self._workspace_names[session_id] = f"channel/{channel}"
            self._channel_contexts[session_id] = (
                f"channel:#{name} ({visibility}) id:{channel}"
            )

    async def _resolve_mpim_members(self, channel: str) -> list[str]:
        """Resolve display names of all members in a group DM."""
        try:
            resp = await self._app.client.conversations_members(channel=channel)
            member_ids = resp.get("members", [])
        except Exception as exc:
            logger.warning("Failed to list mpim members for %s: %s", channel, exc)
            return ["unknown"]
        names = []
        for uid in member_ids:
            if uid == self._user_id:
                continue
            names.append(await self._resolve_sender(uid))
        return names or ["unknown"]


def main() -> None:
    import argparse
    import sys

    from claude_on_the_fly import envfile, slack_manifest
    from claude_on_the_fly.heartbeat import (
        InstanceAlreadyClaimed,
        InstanceLockUnavailable,
    )
    from claude_on_the_fly.orchestrator import run
    from claude_on_the_fly.preflight import run_slack

    parser = argparse.ArgumentParser(prog="claude-slack")
    parser.add_argument(
        "--manifest",
        action="store_true",
        help="generate a Slack app manifest for this install, then exit",
    )
    parser.add_argument(
        "--mode",
        choices=slack_manifest.MODES,
        help="manifest token kind; asked interactively when omitted",
    )
    parser.add_argument("--name", help="app name as it appears in Slack")
    parser.add_argument(
        "--command",
        help="slash command to declare, e.g. /cof-yourname (bot mode only)",
    )
    parser.add_argument(
        "--out", help="write the manifest here instead of stdout (flag mode)"
    )
    parser.add_argument(
        "--migrate-workspaces",
        action="store_true",
        help="fold every old per-thread directory into its shared workspace "
        "(dry run unless --apply); stop the daemon first",
    )
    parser.add_argument(
        "--apply", action="store_true", help="with --migrate-workspaces: move"
    )
    args = parser.parse_args()

    if args.manifest:
        raise SystemExit(
            slack_manifest.generate(
                mode=args.mode, name=args.name, command=args.command, out=args.out
            )
        )

    envfile.load_into_process()
    if args.migrate_workspaces:
        raise SystemExit(migrate_workspaces(apply=args.apply))
    app_token, token, user_id = run_slack()
    # Sender lists are left unset on purpose: unset means "read the config on every
    # message", which is what makes adding an allowed sender take effect without a
    # restart. preflight has already validated them and refused to start on a broken
    # one.
    frontend = SlackFrontend(app_token=app_token, token=token, user_id=user_id)
    try:
        asyncio.run(run(frontend, platform="slack"))
    except (InstanceAlreadyClaimed, InstanceLockUnavailable) as exc:
        # An operator-facing refusal with its remedy in the message, not a
        # traceback. The supervisor already treats exit 2 as a clean refusal.
        sys.stderr.write(f"claude-slack: {exc}\n")
        raise SystemExit(2) from None


def migrate_workspaces(*, apply: bool) -> int:
    """`claude-slack --migrate-workspaces`: plan, print, and with `apply` move.

    The lookups need only a bearer token, so the full preflight (Socket Mode app
    token, sender lists) is not run: an operator migrating a data directory may
    do it from a host where the daemon is not configured to start.

    The token is read the way the daemon receives it, `DATA_DIR/.env` merged over
    the shell (`envfile.daemon_environment`). `main` once loaded `.env` by
    searching upward from this module's directory, so a hand-run CLI never saw
    `DATA_DIR/.env`: measured on a deployed host, the dry run
    asked for `SLACK_TOKEN` with the token sitting in `.env` beside the workspaces.
    """
    import sys

    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError

    from claude_on_the_fly import checks, envfile, migration, settings

    _, token = checks.resolve_slack_token(
        settings.environment(envfile.daemon_environment())
    )
    if not token:
        sys.stderr.write("claude-slack: set SLACK_TOKEN to resolve names to ids\n")
        return 2
    try:
        directory = migration.SlackDirectory(WebClient(token))
    except SlackApiError as exc:
        # `token_revoked`, `missing_scope`, and the like: an operator problem
        # with its name in it, not a traceback.
        sys.stderr.write(f"claude-slack: Slack refused the lookup: {exc}\n")
        return 2
    plans = migration.plan_slack(DATA_DIR, directory)
    print(migration.render_plans(plans))
    if not apply:
        print("dry run; add --apply to move")
        return 0
    print(f"moved {migration.apply_plans(plans, DATA_DIR)} directories")
    return 0


if __name__ == "__main__":  # pragma: no cover
    main()
