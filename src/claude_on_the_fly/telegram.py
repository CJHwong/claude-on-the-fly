"""Telegram frontend."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import secrets
import tempfile
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.helpers import escape_markdown

from claude_on_the_fly import logs, sandbox, settings
from claude_on_the_fly.agent import (
    DATA_DIR,
    InboxQuotaExceeded,
    Response,
    footer_parts,
    inbox_full_line,
    inbox_path,
    install_download,
    persona_for,
    read_attachment,
    release_inbox_placeholder,
    sender_marker,
    workspace_path,
)
from claude_on_the_fly.approvals import ApprovalRequest
from claude_on_the_fly.output_sanitize import mask_secrets, strip_controls
from claude_on_the_fly.protocol import Frontend, IncomingMessageHandler, LegacyWorkspace
from claude_on_the_fly.slack_mrkdwn import MAX_REPLY_MESSAGES, truncate_reply
from claude_on_the_fly.slack_mrkdwn import split_blocks as _split_blocks_chars

if TYPE_CHECKING:
    from claude_on_the_fly.orchestrator import Orchestrator

logger = logging.getLogger(__name__)


def _masked_text(text: str) -> str:
    """Reply/card text with controls stripped and secrets masked.

    Strip first so an escape/zero-width split cannot hide a token
    from the masker; applied at the send boundary so a credential
    the agent quotes is not published into the chat.
    """
    return mask_secrets(strip_controls(text))[0]


def _decided_text(request: ApprovalRequest) -> str:
    """Retired-card text: kind + digest prefix for a digest subject.

    The scope carries command arguments; after the decision they are
    a standing copy in the chat of whatever the command carried.
    A readable no-digest subject keeps its masked scope/subject.
    """
    match = re.search(r"(?:#|:)([0-9a-f]{32,64})$", request.subject)
    if match:
        kind = re.split(r"[:#]", request.subject, maxsplit=1)[0]
        kind = _masked_text(kind)[:32] or "request"
        return f"{kind} sha256:{match.group(1)[:12]}"
    return _masked_text(request.scope or request.subject)


MAX_MESSAGE_LENGTH = 4096
MEDIA_GROUP_WAIT = 0.5
# Telegram's sendPhoto only rasterizes these. SVG and everything else must go
# as a document or it 400s with Image_process_failed.
PHOTO_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
# Persists the current /new session token per chat so a restart resumes the
# session the user was last on, instead of snapping back to the base session.
# Base sessions (no token) need no entry — their UUID is deterministic.
SESSIONS_FILE = DATA_DIR / "state" / "telegram-sessions.json"
# The shape `_mint_session_token` produces (%Y%m%d-%H%M%S); anything else
# in the saved file is not a token this build minted and is dropped (J14).
_SESSION_TOKEN_RE = re.compile(r"\d{8}-\d{6}")
_MAX_SAVED_SESSIONS = 10000
# Highest update_id already claimed, persisted so a redelivery after a restart
# is dropped instead of executed a second time. Telegram update_ids increase
# monotonically per bot, so one integer is the whole ledger -- the same shape
# as slack_watermarks, minus the per-conversation map.
WATERMARK_FILE = DATA_DIR / "state" / "telegram-update-watermark.json"
# Private chats only. This frontend is built as a single-operator DM
# (`channel_context`, `persona_source`, the approval fallback all assume it);
# group and supergroup chats were previously accepted by omission, which put
# replies and approval cards in front of every group member. They are now
# rejected explicitly, as are channels and any other chat type.
ALLOWED_CHAT_TYPES = frozenset({"private"})
# Cap on remembered generated-label entries and spent shortcut menus. Both are
# keyed per message and normally retired by a tap; the caps bound the store
# for a long-running daemon whose messages are never tapped.
SUGGESTION_LABEL_CAP = 500
SUGGESTION_SPENT_CAP = 500
# Freshness bound for an inbound message/command. Telegram queues updates
# while the bot is down; without a bound, a command typed hours ago
# executes on restart as if it were just sent. Two hours is generous for
# a restart and short enough that a stale instruction is not obeyed.
# A date further than the skew allowance in the future is likewise not
# a message from now.
MESSAGE_MAX_AGE = timedelta(hours=2)
MESSAGE_MAX_FUTURE_SKEW = timedelta(minutes=5)
# Per-sender quota for suggestion taps, mirroring Slack's button gate:
# twenty dispatched tap-turns in ten minutes.
SUGGESTION_TURN_LIMIT = 20
SUGGESTION_TURN_WINDOW_SECONDS = 600.0


def _utf16_len(text: str) -> int:
    """Length in UTF-16 code units, the unit Telegram's limit counts in.

    Characters outside the BMP (most emoji) are one Python character
    but two UTF-16 code units, so a chunk measured in Python
    characters can be up to twice Telegram's 4096 limit and bounce
    with "message is too long" -- losing the reply, or worse, the
    approval card.
    """
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _split_utf16(text: str, limit: int) -> list[str]:
    """Losslessly split `text` into chunks of at most `limit` UTF-16 units.

    Line boundaries are preferred; a single line longer than the limit
    is hard-cut, never inside a surrogate pair (a Python character is
    never split, so pairs stay intact by construction).
    """
    chunks: list[str] = []
    current = ""
    current_units = 0
    for line in text.splitlines(keepends=True) or [""]:
        line_units = _utf16_len(line)
        if line_units > limit:
            if current:
                chunks.append(current)
                current, current_units = "", 0
            piece = ""
            piece_units = 0
            for char in line:
                char_units = 2 if ord(char) > 0xFFFF else 1
                if piece_units + char_units > limit and piece:
                    chunks.append(piece)
                    piece, piece_units = "", 0
                piece += char
                piece_units += char_units
            current, current_units = piece, piece_units
            continue
        if current_units + line_units > limit and current:
            chunks.append(current)
            current, current_units = "", 0
        current += line
        current_units += line_units
    if current or not chunks:
        chunks.append(current)
    return chunks


def split_blocks(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Split a reply into Telegram-sized chunks, measured in UTF-16 units.

    The shared splitter's markdown-aware cut points (blank lines,
    fences, tables) are kept; any chunk it returns that is within the
    character limit but over the UTF-16 limit -- emoji-dense text --
    is re-split by UTF-16 units. Lossless either way:
    ``"".join(split_blocks(text)) == text``.
    """
    chunks: list[str] = []
    for chunk in _split_blocks_chars(text, limit=limit):
        if _utf16_len(chunk) <= limit:
            chunks.append(chunk)
        else:
            chunks.extend(_split_utf16(chunk, limit))
    return chunks


def _forward_origin_text(msg) -> str:
    """Attribution line for a forwarded message, or "" when not forwarded.

    `forward_origin` is Telegram's own record of where the content came
    from -- a user, a hidden user, a chat, or a channel -- and it is the
    difference between "the operator said this" and "the operator relayed
    somebody else's words". The origin's stable id rides along where
    Telegram provides one; a hidden user's name is all there is, and is
    labelled as unverified. Anything that is not a recognisable origin
    object (a partial or synthetic message) yields no line rather than a
    guessed one.
    """
    origin = getattr(msg, "forward_origin", None)
    if origin is None:
        return ""
    kind = getattr(origin, "type", None)
    # PTB's MessageOriginType is a str enum; a plain string is its value.
    if not isinstance(kind, str):
        return ""
    date = getattr(origin, "date", None)
    when = f" at {date.isoformat()}" if isinstance(date, datetime) else ""
    if kind == "user":
        sender = getattr(origin, "sender_user", None)
        sender_id = getattr(sender, "id", None)
        name = getattr(sender, "username", None) or getattr(sender, "first_name", None)
        who = f"{name} (id {sender_id})" if name else f"user id {sender_id}"
        return f"Forwarded from {who}{when}."
    if kind == "hidden_user":
        name = getattr(origin, "sender_user_name", "") or "unknown"
        return f"Forwarded from {name} (hidden user, unverified){when}."
    if kind == "chat":
        chat = getattr(origin, "sender_chat", None)
        title = getattr(chat, "title", None) or getattr(chat, "username", None)
        chat_id = getattr(chat, "id", None)
        signature = getattr(origin, "author_signature", None)
        who = f"{title} (chat id {chat_id})" if title else f"chat id {chat_id}"
        if signature:
            who += f", signed {signature}"
        return f"Forwarded from {who}{when}."
    if kind == "channel":
        chat = getattr(origin, "chat", None)
        title = getattr(chat, "title", None) or getattr(chat, "username", None)
        chat_id = getattr(chat, "id", None)
        message_id = getattr(origin, "message_id", None)
        signature = getattr(origin, "author_signature", None)
        who = f"{title} (chat id {chat_id})" if title else f"chat id {chat_id}"
        if signature:
            who += f", signed {signature}"
        return f"Forwarded from channel {who}, message {message_id}{when}."
    return ""


def _fence_forwarded(text: str, origin_line: str) -> str:
    """Forwarded content fenced as untrusted, origin line inside the fence.

    The operator relayed these words; they did not write them. Fencing
    (with the origin attribution) is what keeps a forwarded instruction
    from posing as the operator's own.
    """
    from claude_on_the_fly.output_sanitize import wrap_untrusted

    body = f"{origin_line}\n\n{text}" if origin_line else text
    return wrap_untrusted(body, "telegram:forwarded-message")


class TelegramFrontend(Frontend):
    def __init__(self, token: str, allowed_user_id: int) -> None:
        self._token = token
        self._allowed_user_id = allowed_user_id
        self._app: Application | None = None
        self._on_message: IncomingMessageHandler | None = None
        self._orchestrator: Orchestrator | None = None
        self._media_groups: dict[str, dict] = {}
        # The event loop only holds a weak reference to a bare create_task, so a
        # flush sleeping out its MEDIA_GROUP_WAIT can be garbage-collected before
        # it ever delivers the album. Hold a strong reference until it finishes.
        self._flush_tasks: set[asyncio.Task[None]] = set()
        self._chat_names: dict[int, str] = {}
        # chat_id -> current session token (a /new timestamp). Absent = the base
        # session (no suffix). Tokens are unique and never recycle, so pruning
        # old workspaces can't make a future session collide with a stale one.
        self._session_tokens: dict[int, str] = {}
        # nonce -> future awaiting an approve/deny tap. Keyed by nonce because
        # Telegram caps callback_data at 64 bytes, too small for a host plus
        # port plus scope, and short enough that a subject would get truncated
        # into ambiguity.
        self._pending_approvals: dict[str, asyncio.Future[bool]] = {}
        # nonce -> {(chat_id, message_id)} cards posted for it, so a tap
        # can be compared against the card that asked.
        self._pending_approval_cards: dict[str, set[tuple[int, int]]] = {}
        # sender_id -> monotonic suggestion-tap dispatch times (quota).
        self._suggestion_turn_times: dict[int, list[float]] = {}
        # (chat_id, message_id) -> suggestion labels. Labels cannot ride the
        # 64-byte callback_data, so the tap resolves them from the message
        # that carried them. Message ids are only unique per chat, so the key
        # carries the chat id too. Entries are dropped when the message's menu
        # retires and pruned past SUGGESTION_LABEL_CAP for replies nobody ever
        # taps.
        self._suggestion_labels: OrderedDict[tuple[int, int], list[str]] = OrderedDict()
        # (chat_id, message_id) -> None for menus already tapped. The keyboard
        # retire is a cosmetic edit that can fail (an API error, a message too
        # old to edit); this is the synchronous guard that actually stops a
        # re-tap from sending twice.
        self._spent_menus: dict[tuple[int, int], None] = {}
        # Highest claimed update_id; None until the first claim. Loaded lazily
        # (and in `start`) so constructing a frontend never touches disk.
        self._watermark: int | None = None
        self._watermark_loaded = False

    def set_orchestrator(self, orchestrator: object) -> None:
        from claude_on_the_fly.orchestrator import Orchestrator

        if not isinstance(orchestrator, Orchestrator):
            raise TypeError(f"Expected Orchestrator, got {type(orchestrator)}")
        self._orchestrator = orchestrator

    def route_for(self, chat_id: int) -> dict:
        """What a pending turn needs journaled beyond its chat id.

        A Telegram chat id is the address, so nothing is needed to reach the
        conversation. The pinned `/new` token is another matter: it decides the
        workspace folder, and `_load_sessions` only runs once `start` does, which
        is after pending turns are replayed. Without it here, a replayed turn
        would resume the journaled session in the base session's workspace.
        """
        token = self._session_tokens.get(chat_id)
        return {"session_token": token} if token else {}

    def restore_route(self, chat_id: int, route: dict) -> None:
        """Put a journaled `/new` token back before its turn is replayed."""
        token = route.get("session_token")
        if isinstance(token, str) and token:
            self._session_tokens[chat_id] = token

    def workspace_name(self, chat_id: int) -> str:
        # User-controlled usernames and first names are display data, never
        # filesystem identifiers. The Telegram chat id is platform-assigned and
        # therefore cannot traverse the workspace or change the seatbelt project
        # grant. Existing name-based workspaces are intentionally not reused.
        #
        # One directory per chat. `/new` mints a session token that seeds the
        # session uuid (`set_session_token`) and nothing else: a fresh session in
        # the same directory, with the same files and the same workspace memory.
        return f"telegram/{chat_id}"

    def display_label(self, chat_id: int) -> str:
        """`telegram/12345 hoss` — the chat id plus who is talking in it.

        The id stays in front: it keys the workspace directory and the tmux
        session, so the dashboard row still matches the rest of the dashboard.
        A chat the bot has not seen a message from yet has no name to add, and
        a person with neither a username nor a first name has their own chat id
        stored as the name, which is not worth printing twice.
        """
        name = self.workspace_name(chat_id)
        sender = self._chat_names.get(chat_id, "")
        return f"{name} {sender}" if sender and sender != str(chat_id) else name

    def legacy_workspace(self, chat_id: int) -> LegacyWorkspace | None:
        """The `<chat_id>-<token>` directory a `/new` session used to get.

        Only the pinned token's directory: the sessions before it are not
        resumable from here either way, so their directories stay as they are.
        """
        token = self._session_tokens.get(chat_id)
        if not token:
            return None
        return LegacyWorkspace(f"telegram/{chat_id}-{token}", token)

    def sender_name(self, chat_id: int) -> str:
        return self._chat_names.get(chat_id, "unknown")

    def sender_identity(self, chat_id: int) -> str:
        """Stable platform identity used for prompt/memory routing."""
        return str(chat_id)

    def channel_context(self, chat_id: int) -> str:
        return "dm"  # enforced: `_allowed` rejects non-private chats

    def session_facts(self, chat_id: int) -> dict[str, str]:
        facts = {"conversation": f"dm chat {chat_id}", "sender_id": str(chat_id)}
        name = self._chat_names.get(chat_id)
        if name:
            facts["sender_name"] = name
        return facts

    def persona_source(self, chat_id: int) -> Path | None:
        """The `telegram.personas` file for this chat, or None.

        One key, the chat id: Telegram has a single authorized operator, so there
        is no channel or sender to distinguish. It is still worth having -- a second
        daemon aimed at the same person is a different bot with a different job --
        and `default` covers every chat without naming an id.
        """
        return persona_for("telegram", (str(chat_id),))

    def describe(self) -> dict[str, str]:
        from claude_on_the_fly.orchestrator import _redact_token

        allowed = self._current_allowed_user_id()
        return {
            "bot_token": _redact_token(self._token),
            "allowed_user_id": (
                str(allowed) if allowed is not None else "invalid (denying all)"
            ),
        }

    # --- Session persistence ---

    def _load_sessions(self) -> None:
        """Seed _session_tokens from disk and push each onto the orchestrator so
        the workspace suffix and session UUID resume in step after a restart.

        Per-entry validation (J14): one malformed record used to raise
        ValueError out of the dict comprehension and take the whole load
        (and every other chat's session) down with it, and a token of any
        shape was trusted into a workspace suffix. Bad entries are
        skipped and counted in the log; good ones still resume.
        """
        try:
            data = json.loads(SESSIONS_FILE.read_text())
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            logger.warning(
                "telegram: %s is not a mapping, ignoring saved sessions",
                SESSIONS_FILE,
            )
            return
        tokens: dict[int, str] = {}
        dropped = 0
        for raw_id, raw_token in data.items():
            try:
                chat_id = int(str(raw_id).strip())
            except (TypeError, ValueError):
                dropped += 1
                continue
            if (
                not isinstance(raw_token, str)
                or not _SESSION_TOKEN_RE.fullmatch(raw_token)
                or len(tokens) >= _MAX_SAVED_SESSIONS
            ):
                dropped += 1
                continue
            tokens[chat_id] = raw_token
        if dropped:
            logger.warning(
                "telegram: dropped %d unusable saved session entr%s from %s",
                dropped,
                "y" if dropped == 1 else "ies",
                SESSIONS_FILE,
            )
        self._session_tokens = tokens
        for chat_id, token in self._session_tokens.items():
            if self._orchestrator:
                self._orchestrator.set_session_token(chat_id, token)

    def _save_sessions(self) -> None:
        """Persist session tokens atomically at 0600 (J14).

        The plain write_text this replaces truncated in place at umask
        mode: a crash mid-write left a torn file the loader then dropped
        wholesale, and the tokens (which name session workspaces) were
        world-readable on a shared host.
        """
        tmp = SESSIONS_FILE.with_name(f".{SESSIONS_FILE.name}.tmp-{os.getpid()}")
        try:
            parent_existed = os.path.lexists(SESSIONS_FILE.parent)
            SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not parent_existed:
                with contextlib.suppress(OSError):
                    os.chmod(SESSIONS_FILE.parent, 0o700)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            flags |= getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(tmp, flags, 0o600)
            except FileExistsError:
                os.unlink(tmp)
                fd = os.open(tmp, flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(
                    json.dumps({str(k): v for k, v in self._session_tokens.items()})
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, SESSIONS_FILE)
        except OSError:
            logger.exception(
                "telegram: failed to persist sessions to %s", SESSIONS_FILE
            )
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    # --- Lifecycle ---

    async def start(self, on_message: IncomingMessageHandler) -> None:
        self._on_message = on_message
        self._load_sessions()
        self._load_watermark()
        self._app = Application.builder().token(self._token).build()
        self._app.add_handler(CommandHandler("new", self._cmd_new))
        self._app.add_handler(CommandHandler("status", self._cmd_status))
        # A real bot command rather than Slack's `$compact` text prefix: Telegram
        # delivers slash commands everywhere, so the `$` workaround Slack needs
        # (its own slash commands are blocked inside threads) buys nothing here.
        # The client's command menu is not part of that and this does not provide
        # it: the menu lists only what `setMyCommands` registered, and nothing in
        # this code calls it, so every command here is typed rather than picked.
        self._app.add_handler(CommandHandler("compact", self._cmd_compact))
        # Model and stop, the two commands Slack spells as `$` text prefixes. Real
        # bot commands here for the reason directly above.
        self._app.add_handler(CommandHandler("model", self._cmd_model))
        self._app.add_handler(CommandHandler("stop", self._cmd_stop))
        self._app.add_handler(
            MessageHandler(
                (filters.TEXT | filters.Document.ALL | filters.PHOTO)
                & ~filters.COMMAND,
                self._on_update,
            )
        )
        self._app.add_handler(
            MessageHandler(
                filters.VOICE | filters.AUDIO | filters.VIDEO | filters.Sticker.ALL,
                self._on_unsupported,
            )
        )
        self._app.add_handler(
            CallbackQueryHandler(self._on_approval_tap, pattern=r"^cotf-(grant|deny):")
        )
        self._app.add_handler(
            CallbackQueryHandler(self._on_suggestion_tap, pattern=r"^cotf-sugg:")
        )
        self._app.add_handler(
            CallbackQueryHandler(self._on_done_tap, pattern=r"^cotf-done:")
        )
        await self._app.initialize()
        await self._app.start()
        if not self._app.updater:
            raise RuntimeError("Application has no updater")
        await self._app.updater.start_polling()
        logger.info("Telegram bot started polling.")

    async def stop(self) -> None:
        if self._app:
            if self._app.updater:
                await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()

    # --- Runtime permission approvals ---

    def _approvers(self) -> set[int]:
        """Who may approve gated actions, re-read on every decision.

        `telegram.approvers` (config.yaml list, or TELEGRAM_APPROVERS
        comma-separated in the environment -- `settings.lookup` sees
        both) names the approvers explicitly; only they may tap
        Approve, and approval cards are sent to them. Unset, the
        allowed user is the approver, as before. Set-but-empty (an
        explicit `approvers: []`) means nobody may approve, and a
        malformed list also approves nobody: both fail closed rather
        than silently widening back to the allowed user, mirroring
        Slack's approvers handling. `lookup` distinguishes unset
        (None) from set-empty (""), which `get` cannot.
        """
        raw = settings.lookup("TELEGRAM_APPROVERS")
        if raw is None:
            allowed = self._current_allowed_user_id()
            return {allowed} if allowed is not None else set()
        approvers: set[int] = set()
        for token in raw.split(","):
            token = token.strip()
            if not token:
                continue
            try:
                value = int(token)
            except ValueError:
                logger.error(
                    "telegram: invalid telegram.approvers %r (expected a "
                    "list of user ids); nobody can approve until it is fixed",
                    raw,
                )
                return set()
            if value <= 0:
                logger.error(
                    "telegram: invalid telegram.approvers %r (user ids are "
                    "positive); nobody can approve until it is fixed",
                    raw,
                )
                return set()
            approvers.add(value)
        return approvers

    def _approval_recipients(self, chat_id: int | None = None) -> list[int]:
        """DM chat ids an approval card goes to.

        The session's own chat when that chat is an approver's DM, so
        the question appears where the work is; otherwise every
        approver's DM (a Telegram DM chat id equals the user id, so
        these are never groups). With approvers unset this is exactly
        the old behaviour: the session chat, or the allowed user's DM
        for sessionless work. With approvers set, a card never lands
        in a chat whose occupant cannot decide it -- and never only
        there, where a bystander could read the gated detail.
        """
        approvers = self._approvers()
        if chat_id is not None and chat_id in approvers:
            return [chat_id]
        return sorted(approvers)

    def _approval_chat(self, chat_id: int | None = None) -> int | None:
        """Where an approval prompt goes (first recipient; see
        `_approval_recipients` for the full routing)."""
        if chat_id is not None:
            return chat_id
        recipients = self._approval_recipients(None)
        return recipients[0] if recipients else None

    async def ask_approval(
        self, request: ApprovalRequest, chat_id: int | None = None
    ) -> bool:
        """Post an approve/deny keyboard and wait for a tap.

        The caller (approvals.ApprovalBroker) owns the timeout and treats any
        exception as a denial, so this only has to resolve or raise.
        """
        recipients = self._approval_recipients(chat_id)
        if not recipients:
            # Nobody may approve (invalid allowed_user_id with approvers
            # unset, an explicit empty approvers list, or a malformed
            # one), so no tap could ever grant this; posting the card
            # would only leak its detail.
            logger.error(
                "telegram: approval denied, no approvers configured "
                "(check telegram.approvers / telegram.allowed_user_id)"
            )
            return False
        if not self._app:
            return False
        nonce = secrets.token_urlsafe(8)
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending_approvals[nonce] = future
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Approve", callback_data=f"cotf-grant:{nonce}"
                    ),
                    InlineKeyboardButton("Deny", callback_data=f"cotf-deny:{nonce}"),
                ]
            ]
        )
        minutes = request.ttl_seconds / 60
        # Escaped, not interpolated raw. Parts of a subject/detail are agent-
        # reachable -- a broker route-scope request carries the path tail the agent
        # asked for -- so unescaped Markdown here lets the agent style the operator's
        # own prompt, hiding the real subject behind formatting or a fake verdict
        # line. Escaping keeps the one text the operator must be able to trust
        # literal.
        subject = escape_markdown(_masked_text(request.subject), version=1)
        detail = escape_markdown(_masked_text(request.detail), version=1)
        # Same split as the Slack card: an `origin` requester has a digest for a
        # subject, so the readable label leads and the digest drops to the footer
        # where it is still available for matching against the grant log.
        # The footer is the lifetime and nothing else. Repeating the subject, or the
        # scope in front of it, said the same thing the detail block already says --
        # see slack._approval_footer for the card that made that obvious.
        foot = f"Grant lasts {minutes:.0f} min and dies on restart."
        if request.origin:
            head = f"*Permission request* ({escape_markdown(_masked_text(request.origin), version=1)})"
        else:
            head = f"*Permission request*\n\n`{subject}`"
        # One card per approver DM, all carrying the same nonce: the
        # first tap decides, and every card is retired with the verdict
        # so no approver is left looking at a live keyboard for a
        # settled request. A send that fails for one approver (they
        # never started the bot, say) does not deny the others their
        # chance to decide; only if no card lands at all is this a
        # denial, raised so the broker logs it as one.
        posted: list[tuple[int, int]] = []
        send_error: Exception | None = None
        for recipient in recipients:
            try:
                message = await self._app.bot.send_message(
                    chat_id=recipient,
                    text=f"{head}\n\n{detail}\n\n{foot}",
                    parse_mode="Markdown",
                    reply_markup=keyboard,
                    # The detail names the host the agent asked for, so a
                    # preview would fetch the very destination being gated
                    # -- from the operator's client, before any decision,
                    # which is both noise and a small leak of the pending
                    # request. Also keeps the buttons above the fold.
                    disable_web_page_preview=True,
                )
                posted.append((recipient, message.message_id))
                self._approval_cards().setdefault(nonce, set()).add(
                    (recipient, message.message_id)
                )
            except Exception as exc:
                send_error = exc
                logger.warning(
                    "telegram: could not post approval card to approver %s: %s",
                    recipient,
                    exc,
                )
        if not posted:
            self._pending_approvals.pop(nonce, None)
            self._approval_cards().pop(nonce, None)
            # `recipients` is non-empty (checked above), so every recipient
            # either posted a card or recorded why it could not.
            assert send_error is not None
            raise send_error
        granted = False
        try:
            granted = await future
        finally:
            # Reached on the caller's timeout cancellation too, so a stale
            # nonce can never accumulate or be answered later. The prompts
            # are retired in here for the same reason: on the timeout path
            # the cancellation used to skip it, leaving a spent card with a
            # live-looking keyboard in the chat forever.
            self._pending_approvals.pop(nonce, None)
            self._approval_cards().pop(nonce, None)
            verdict = "APPROVED" if granted else "DENIED"
            for recipient, message_id in posted:
                try:
                    await self._retire_approval(recipient, message_id, request, verdict)
                except Exception:
                    # Never let a cosmetic edit change the answer, but never
                    # lose it either: `_retire_approval` already logs the
                    # BadRequest it expects, so anything arriving here is a
                    # surprise and the one place it would be visible is this
                    # log line.
                    logger.exception("telegram: retiring the approval prompt failed")
        return granted

    async def _retire_approval(
        self, chat_id: int, message_id: int, request: ApprovalRequest, verdict: str
    ) -> None:
        """Strip the buttons and stamp the outcome so the prompt can't be reused."""
        if self._app is None:
            return
        # The scope, not the subject: a subject is the grant key, scoped to the
        # program, so this read "Permission approved / bash:chmod" -- a record that
        # does not say which file. The scope carries the arguments.
        decided = _decided_text(request)
        try:
            await self._app.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=(
                    f"*Permission {verdict}*\n\n`{escape_markdown(decided, version=1)}`"
                ),
                parse_mode="Markdown",
            )
        except BadRequest as exc:
            logger.warning("could not retire approval prompt: %s", exc)

    def _approval_cards(self) -> dict[str, set[tuple[int, int]]]:
        cards = getattr(self, "_pending_approval_cards", None)
        if cards is None:
            cards = self._pending_approval_cards = {}
        return cards

    def _suggestion_times(self) -> dict[int, list[float]]:
        times = getattr(self, "_suggestion_turn_times", None)
        if times is None:
            times = self._suggestion_turn_times = {}
        return times

    async def _on_approval_tap(
        self, update: Update, ctx: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Resolve a pending approval from a button tap."""
        query = update.callback_query
        if query is None or not query.data:
            return
        await query.answer()
        # Only an approver may widen policy. Without this any user who
        # can see the message could grant the agent a new host; with
        # telegram.approvers set, even the allowed user cannot approve
        # unless listed.
        if not self._approval_authorized(update):
            logger.warning(
                "ignoring approval tap from unauthorized user %s",
                update.effective_user.id if update.effective_user else "unknown",
            )
            return
        if not self._claim_update(update):
            return
        action, _, nonce = query.data.partition(":")
        future = self._pending_approvals.get(nonce)
        if future is None or future.done():
            logger.info("approval tap for unknown or settled nonce %s", nonce)
            return
        # The tap must come from a card this request posted: same chat,
        # same message. A tap carrying no message cannot be compared and
        # is refused when cards are on record.
        cards = self._approval_cards().get(nonce)
        if cards:
            message = query.message
            tapped = (
                (message.chat.id, message.message_id) if message is not None else None
            )
            if tapped not in cards:
                logger.warning(
                    "ignoring approval tap from %s for a card posted to %s",
                    tapped,
                    sorted(cards),
                )
                return
        future.set_result(action == "cotf-grant")

    async def _on_suggestion_tap(
        self, update: Update, ctx: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Send a preset follow-up from a shortcut button as the next message."""
        query = update.callback_query
        if query is None or not query.data:
            return
        if not self._allowed(update):
            await query.answer()
            logger.warning(
                "ignoring suggestion tap from unauthorized user %s",
                update.effective_user.id if update.effective_user else "unknown",
            )
            return
        if not self._claim_update(update):
            await query.answer()
            return
        index = self._suggestion_index(query.data)
        message = query.message
        key = (message.chat.id, message.message_id) if message is not None else None
        # Labels are keyed to the message that carried them; a miss means the
        # store died with a restart, and there is no static list to fall back
        # to, so the tap is dropped rather than guessing.
        labels = self._suggestion_labels.get(key) if key else None
        label = (
            labels[index] if labels is not None and 0 <= index < len(labels) else None
        )
        if label is None:
            await query.answer(text="This option is no longer available.")
            logger.info("suggestion tap for unknown index, dropping")
            return
        # Per-sender quota, the same conservative bound Slack's button
        # gate uses. Refused before the menu is spent, so the tapper can
        # retry when the window slides.
        sender_id = update.effective_user.id if update.effective_user else 0
        now = time.monotonic()
        times = [
            t
            for t in self._suggestion_times().get(sender_id, [])
            if now - t < SUGGESTION_TURN_WINDOW_SECONDS
        ]
        self._suggestion_times()[sender_id] = times
        if len(times) >= SUGGESTION_TURN_LIMIT:
            await query.answer(
                text="Too many turns in a short window; try again shortly."
            )
            logger.info("suggestion tap from %s refused: quota", sender_id)
            return
        # Telegram gives a tapped button no selected state, so the menu is
        # retired on any tap: the toast says what was sent, and the ✓ remnant
        # says it again for anyone scrolling back. The retire is cosmetic and
        # can fail, so the spent set below is what actually enforces one tap,
        # one message.
        if key is not None:
            if key in self._spent_menus:
                await query.answer(text="This option is no longer available.")
                logger.info("suggestion tap on spent menu, dropping")
                return
            self._spent_menus[key] = None
            if len(self._spent_menus) > SUGGESTION_SPENT_CAP:
                self._spent_menus.pop(next(iter(self._spent_menus)))
        await query.answer(text=f"Sent: {label}")
        if message is not None and self._app is not None:
            try:
                await self._app.bot.edit_message_reply_markup(
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    reply_markup=self._marked_keyboard(label),
                )
            except TelegramError as exc:
                # The label was already sent; only the cosmetic mark failed.
                logger.warning("could not retire suggestion menu: %s", exc)
            finally:
                # Retiring the menu also drops this message's generated
                # labels: the menu is spent regardless of whether the edit
                # went through, so the store entry is done either way.
                if key is not None:
                    self._suggestion_labels.pop(key, None)
        if self._on_message is None or update.effective_chat is None:
            return
        chat_id = update.effective_chat.id
        sender = self._chat_names.get(chat_id, "unknown")
        self._suggestion_times().setdefault(sender_id, []).append(time.monotonic())
        # Same sender marker a typed message carries, so the agent sees who
        # pressed the button.
        await self._on_message(chat_id, f"{sender_marker(chat_id, sender)} {label}")

    async def _on_done_tap(
        self, update: Update, ctx: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """A spent shortcut button: the label was already sent, just confirm."""
        query = update.callback_query
        if query is not None:
            await query.answer(text="Already sent.")

    @staticmethod
    def _marked_keyboard(label: str) -> InlineKeyboardMarkup:
        """The keyboard after a tap: only the picked button, marked and retired.

        The rest of the menu is dropped rather than left live, so a second
        press cannot send a second message. The ✓ remnant names the pick and
        stays in the chat as history; its `cotf-done` callback is a no-op.
        """
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"✓ {label}", callback_data="cotf-done:0")]]
        )

    @staticmethod
    def _suggestion_index(data: str) -> int:
        """Index out of a `cotf-sugg:<i>` callback; -1 when unparseable."""
        try:
            return int(data.split(":", 1)[1])
        except (IndexError, ValueError):
            return -1

    # --- Sending ---

    async def send(self, chat_id: int, response: Response) -> list[Path] | None:
        if not self._app:
            return []
        text = _masked_text(response.body)
        stats, tools = footer_parts(response, "telegram")
        if stats:
            text = f"{text}\n\n_{stats}_"
        if tools:
            text = f"{text}\n_{tools}_"
        logger.info("chat %s => %s", chat_id, logs.redact(text))
        # One button per row: short labels read better stacked on a phone.
        # Empty suggestions mean no buttons; the store below is how a tap
        # resolves the label back out of this message.
        labels = [_masked_text(label) for label in response.suggestions]
        keyboard = None
        if labels:
            keyboard = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(label, callback_data=f"cotf-sugg:{i}")]
                    for i, label in enumerate(labels)
                ]
            )
        message_id = await self._send_chunked(chat_id, text, keyboard)
        if labels and message_id is not None:
            # Keyed with the chat id: Telegram message ids are only unique
            # within a chat, and a bare id would let one chat's tap resolve
            # another chat's labels.
            key = (chat_id, message_id)
            self._suggestion_labels[key] = list(labels)
            self._suggestion_labels.move_to_end(key)
            while len(self._suggestion_labels) > SUGGESTION_LABEL_CAP:
                self._suggestion_labels.popitem(last=False)
        await self._send_attachments(chat_id, response.attachments)
        return response.attachments

    async def _send_attachments(self, chat_id: int, attachments: list[Path]) -> None:
        """Send outbox files: raster images as photos, everything else as
        documents. Falls back to a document if a photo send is rejected (e.g.
        Telegram can't rasterize the file). Reads each file off the event loop;
        logs and continues per-file."""
        if not self._app:
            return
        for path in attachments:
            kind, _ = mimetypes.guess_type(path.name)
            try:
                data = await asyncio.to_thread(read_attachment, path)
                if kind in PHOTO_MIME_TYPES and await self._try_send_photo(
                    chat_id, path, data
                ):
                    logger.info("sent file %s to chat %s", path.name, chat_id)
                    continue
                await self._app.bot.send_document(
                    chat_id=chat_id, document=data, filename=path.name
                )
                logger.info("sent file %s to chat %s", path.name, chat_id)
            except Exception as exc:
                logger.error("send: failed to send file %s: %s", path.name, exc)

    async def _try_send_photo(self, chat_id: int, path: Path, data: bytes) -> bool:
        """Attempt a photo send with the already-read bytes. Returns False (so
        the caller falls back to a document) when Telegram rejects it."""
        if not self._app:
            return False
        try:
            await self._app.bot.send_photo(chat_id=chat_id, photo=data)
            return True
        except BadRequest as exc:
            logger.warning(
                "send: %s rejected as photo (%s), retrying as document",
                path.name,
                exc,
            )
            return False

    async def send_typing(self, chat_id: int) -> None:
        if self._app:
            await self._app.bot.send_chat_action(chat_id=chat_id, action="typing")

    async def _send_chunked(
        self, chat_id: int, text: str, reply_markup: object | None = None
    ) -> int | None:
        """Send a reply split into chunks; return the last chunk's message id
        (None when nothing was sent), so the caller can key per-message state
        to the message that actually carries the keyboard.

        Splitting is lossless (`split_blocks`, the same splitter Slack uses):
        a single line longer than the limit is cut into limit-sized pieces
        and sent as several messages. The previous line packer truncated
        such a line at the limit and silently dropped the tail.

        The whole reply is capped at `MAX_REPLY_MESSAGES` messages (D09):
        past ~200k characters the text is truncated with a visible notice
        before splitting, so a runaway body cannot become hundreds of
        posts (or make the splitter chew an unbounded string).
        """
        if not text.strip("\n"):
            return None  # empty / newlines only is not a message
        capped = truncate_reply(text, MAX_REPLY_MESSAGES * MAX_MESSAGE_LENGTH)
        chunks = split_blocks(capped, limit=MAX_MESSAGE_LENGTH)
        while len(chunks) > MAX_REPLY_MESSAGES:
            capped = truncate_reply(text, max(1, len(capped) // 2))
            chunks = split_blocks(capped, limit=MAX_MESSAGE_LENGTH)
        last_id: int | None = None
        for index, chunk in enumerate(chunks):
            # The keyboard rides only the last chunk: intermediate chunks are
            # splits of one reply, and the buttons belong on the tail end.
            markup = reply_markup if index == len(chunks) - 1 else None
            last_id = await self._send_msg(chat_id, chunk, reply_markup=markup)
        return last_id

    async def _send_msg(
        self, chat_id: int, text: str, reply_markup: object | None = None
    ) -> int | None:
        """Send one message; return its id, or None when the app is absent."""
        if not self._app:
            raise RuntimeError("App not started")
        # Annotated because the values are not one type: `reply_markup` carries a
        # Telegram markup object, and `parse_mode` is dropped entirely on retry.
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "Markdown",
        }
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        try:
            result = await self._app.bot.send_message(**kwargs)
        except BadRequest:
            kwargs.pop("parse_mode", None)
            result = await self._app.bot.send_message(**kwargs)
        return getattr(result, "message_id", None)

    # --- Receiving ---

    def _private_chat(self, update: Update) -> bool:
        """Whether the update's chat is affirmatively a private chat.

        Fail-closed on absence: a missing chat or a missing/non-string
        chat type is rejected, not waved through on the user check
        alone. A real Telegram chat always carries a string type, so
        absence means a partial or synthetic update -- exactly the
        shape that must not inherit the operator's authority by
        omission. (Non-string objects that are not plain JSON-shaped
        values only occur in test doubles; the wire type is a string
        or absent, and absent is what is rejected here.)
        """
        chat = update.effective_chat
        chat_type = getattr(chat, "type", None) if chat is not None else None
        # Fail closed on every wire-shaped value that is not affirmatively
        # "private": absence, any JSON scalar/container, and any other
        # builtin. PTB delivers ChatType, a str enum whose value is the
        # wire string, so the string check is the real one; a non-string
        # object from outside the wire (a test double) is the only thing
        # that can still pass, and it cannot arrive from Telegram.
        if isinstance(chat_type, str):
            if chat_type not in ALLOWED_CHAT_TYPES:
                logger.warning(
                    "telegram: ignoring update in %s chat %s; "
                    "only private chats are accepted",
                    chat_type,
                    chat.id if chat is not None else "unknown",
                )
                return False
            return True
        if chat_type is None or type(chat_type).__module__ == "builtins":
            logger.warning(
                "telegram: ignoring update with missing/invalid chat type "
                "%r (chat %s); only private chats are accepted",
                chat_type,
                getattr(chat, "id", "unknown") if chat is not None else "unknown",
            )
            return False
        return True

    def _approval_authorized(self, update: Update) -> bool:
        """An approver, in a private chat. Both halves required."""
        user = update.effective_user
        if user is None or user.id not in self._approvers():
            return False
        return self._private_chat(update)

    def _allowed(self, update: Update) -> bool:
        """The configured operator, in a private chat. Both halves required.

        The chat-type half is what keeps replies and approval cards out of
        group chats: without it, the operator typing in a group the bot sits
        in would run turns whose output every member can read. A missing
        chat type rejects (see `_private_chat`): authorization must be
        affirmed, not defaulted into.
        """
        user = update.effective_user
        if user is None or user.id != self._current_allowed_user_id():
            return False
        return self._private_chat(update)

    def _current_allowed_user_id(self) -> int | None:
        """Authorization principal, re-read so revocation applies immediately.

        An invalid value denies everyone (None) rather than falling back to
        the startup value: falling back meant an operator who revoked access
        by editing the id, then typo'd a later edit, silently re-authorized
        the very person they had revoked. Absence is different from invalid:
        unset everywhere keeps the startup value, which is where the id came
        from in the first place.
        """
        raw = settings.get("TELEGRAM_ALLOWED_USER_ID", str(self._allowed_user_id))
        try:
            value = int(raw)
        except (TypeError, ValueError):
            logger.error(
                "telegram.allowed_user_id=%r is not an integer; denying "
                "everyone until it is fixed (not falling back to the "
                "startup value)",
                raw,
            )
            return None
        if value <= 0:
            logger.error(
                "telegram.allowed_user_id=%r is not a positive user id; "
                "denying everyone until it is fixed",
                raw,
            )
            return None
        return value

    # --- Update dedupe (watermark) ---

    def _message_fresh(self, update: Update) -> bool:
        """Whether the update's message date is inside the freshness bound.

        Only a real `datetime` is judged: PTB always delivers one, so a
        missing or non-datetime date is a partial/synthetic update, not a
        wire shape. A stale message (queued while the daemon was down, or
        redelivered after the watermark was lost) and a far-future one are
        both refused -- neither is an instruction from now. Callback taps
        do not come through here: their message date is the card's, and
        the tap itself is the fresh act.
        """
        message = getattr(update, "message", None)
        date = getattr(message, "date", None) if message is not None else None
        if not isinstance(date, datetime):
            return True
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        if now - date > MESSAGE_MAX_AGE:
            logger.warning(
                "telegram: ignoring stale message dated %s (older than %s)",
                date.isoformat(),
                MESSAGE_MAX_AGE,
            )
            return False
        if date - now > MESSAGE_MAX_FUTURE_SKEW:
            logger.warning(
                "telegram: ignoring future-dated message dated %s",
                date.isoformat(),
            )
            return False
        return True

    def _accept(self, update: Update) -> bool:
        """Authorized, fresh, *and* not a redelivery. The gate every
        side-effecting handler runs first.

        Authorization is checked before claiming so an unauthorized update
        cannot advance the watermark past an operator update still queued
        behind it. Freshness is checked before claiming too, so a stale
        queued update does not consume its id.
        """
        return (
            self._allowed(update)
            and self._message_fresh(update)
            and self._claim_update(update)
        )

    def _claim_update(self, update: Update) -> bool:
        """Claim this update_id, or return False for a redelivery/old update.

        Claiming happens before the handler runs and is persisted first, so
        the semantics are at-most-once: a crash mid-turn loses that turn
        rather than re-executing it after restart. For an agent that runs
        commands, a lost message the operator can re-send beats a duplicated
        execution they cannot un-send. The check-and-set has no await in it,
        so concurrent handlers cannot both claim the same id.

        A non-integer update_id cannot be deduped and is let through; real
        Telegram updates always carry an int, so this only affects partial
        or synthetic update objects.
        """
        update_id = getattr(update, "update_id", None)
        if not isinstance(update_id, int) or isinstance(update_id, bool):
            logger.debug(
                "telegram: update without an integer update_id (%r); "
                "cannot dedupe, processing",
                update_id,
            )
            return True
        if not self._watermark_loaded:
            self._load_watermark()
        if self._watermark is not None and update_id <= self._watermark:
            logger.info(
                "telegram: dropping redelivered/old update %s (watermark %s)",
                update_id,
                self._watermark,
            )
            return False
        self._watermark = update_id
        self._save_watermark()
        return True

    def _quarantine_watermark(self, reason: str) -> None:
        """Move a corrupt watermark aside as evidence, never silently reset.

        The old behaviour -- log a warning and start empty -- destroyed
        the evidence and quietly re-opened the redelivery window the
        watermark exists to close. Renaming to `.corrupt` (numbered if
        one is already there) keeps the bytes for the operator while
        letting the daemon start: a corrupt ledger must not take the
        bot down, but it must not vanish either. A rename failure is
        logged and swallowed for the same reason.
        """
        target = WATERMARK_FILE.with_name(WATERMARK_FILE.name + ".corrupt")
        counter = 1
        while target.exists() or target.is_symlink():
            counter += 1
            target = WATERMARK_FILE.with_name(
                f"{WATERMARK_FILE.name}.corrupt.{counter}"
            )
        try:
            os.replace(WATERMARK_FILE, target)
        except OSError as exc:
            logger.error(
                "telegram: watermark %s is corrupt (%s) and could not be "
                "moved aside to %s: %s; starting with an empty watermark, "
                "redelivered updates may re-run",
                WATERMARK_FILE,
                reason,
                target,
                exc,
            )
            return
        logger.error(
            "telegram: watermark %s is corrupt (%s); moved to %s and "
            "starting with an empty watermark -- redelivered updates "
            "may re-run until a new watermark is written",
            WATERMARK_FILE,
            reason,
            target,
        )

    def _load_watermark(self) -> None:
        """Read the persisted watermark; corrupt starts empty, loudly.

        Starting empty degrades to the pre-watermark behaviour (a
        redelivery after restart runs again) instead of stopping the
        daemon, the same trade slack_watermarks and event_dedupe make
        -- but the corrupt file is preserved as `.corrupt` evidence
        (see `_quarantine_watermark`) rather than silently reset.
        A symlinked watermark is corrupt by definition: following it
        would let whoever planted the link choose the ledger.
        """
        self._watermark_loaded = True
        if WATERMARK_FILE.is_symlink():
            self._quarantine_watermark("watermark file is a symlink")
            return
        try:
            raw = json.loads(WATERMARK_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            self._quarantine_watermark(str(exc))
            return
        value = raw.get("update_id") if isinstance(raw, dict) else None
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            self._quarantine_watermark(f"malformed update_id {value!r}")
            return
        if self._watermark is None or value > self._watermark:
            self._watermark = value

    def _save_watermark(self) -> None:
        """Persist the watermark atomically at 0600.

        A write failure is logged and swallowed: the in-memory watermark
        still dedupes within this process, and raising would cost the
        message being handled right now. The staging file is a random
        `mkstemp` name (O_EXCL), never a predictable path a planted
        symlink could redirect. fsync before the rename, and fsync of
        the directory after it, are cheap at human message rates and
        are what make the claim survive a power loss, not just a
        restart.
        """
        tmp_path: Path | None = None
        try:
            WATERMARK_FILE.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{WATERMARK_FILE.name}.",
                suffix=".tmp",
                dir=WATERMARK_FILE.parent,
            )
            tmp_path = Path(tmp_name)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = -1  # owned by the handle now
                    handle.write(json.dumps({"update_id": self._watermark}))
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                if fd >= 0:
                    os.close(fd)
            os.replace(tmp_path, WATERMARK_FILE)
            tmp_path = None
            dir_fd = os.open(WATERMARK_FILE.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as exc:
            logger.warning(
                "telegram: could not write watermark %s: %s",
                WATERMARK_FILE,
                exc,
            )
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    async def _on_update(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._accept(update) or not update.message or not update.effective_chat:
            return
        msg = update.message
        chat_id = update.effective_chat.id
        self._track_name(chat_id, update.effective_user)
        caption = msg.text or msg.caption or ""
        # A forwarded message's words are its originator's, not the
        # operator's: render the origin and fence the content as
        # untrusted before it reaches the agent.
        origin_line = _forward_origin_text(msg)
        if origin_line:
            caption = _fence_forwarded(
                caption or "(forwarded with no text)", origin_line
            )

        file_id, file_name = self._extract_file(msg)

        if file_id and file_name and msg.media_group_id:
            self._enqueue_media_group(
                msg.media_group_id, chat_id, file_id, file_name, caption
            )
            return

        if file_id and file_name:
            line = await self._save_line(chat_id, file_id, file_name)
            text = f"{line}\n{caption or 'Please review the uploaded file.'}"
        else:
            text = caption

        if text:
            sender = self._chat_names.get(chat_id, "unknown")
            text = f"{sender_marker(chat_id, sender)} {text}"
            logger.info("chat %s: %s", chat_id, logs.redact(text))
            if self._on_message:
                await self._on_message(chat_id, text)

    async def _on_unsupported(
        self, update: Update, ctx: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if self._accept(update) and update.message:
            await update.message.reply_text(
                "Audio, video, and stickers aren't supported yet. Send text, files, or images."
            )

    # --- Commands ---

    @staticmethod
    def _mint_session_token() -> str:
        """A unique, sortable token for a /new session. Timestamp-based, so it
        never recycles an old workspace (no disk scan, no counter that resets on
        restart) and survives pruning — deleting a workspace can't make a future
        token collide with a stale one."""
        return datetime.now().strftime("%Y%m%d-%H%M%S")

    async def _cmd_new(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._accept(update) or not update.message or not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        token = self._mint_session_token()
        self._session_tokens[chat_id] = token
        self._save_sessions()  # survive restart — resume this session, not base
        if self._orchestrator:
            # Keep the session UUID in step with the workspace suffix.
            self._orchestrator.set_session_token(chat_id, token)
        await update.message.reply_text(f"New session ({token}).")

    async def _cmd_compact(
        self, update: Update, ctx: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Summarize this chat's history so later turns stop re-paying for it.

        Queued as a turn rather than run here, so it takes its place in FIFO order
        and reports through the same path a reply does. Auto-compaction already
        reached Telegram (it lives in `Orchestrator.on_message`); without this it
        could fire with nothing the user could do to trigger — or to expect — it.
        """
        if not self._accept(update) or not update.message or not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        if not self._orchestrator:
            await update.message.reply_text("Not connected to a session yet.")
            return
        await self._orchestrator.on_compact(chat_id)

    async def _cmd_model(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Pin this conversation to another model or effort.

        The grammar and every refusal live in `model_command`, shared with
        Slack's `$model`, so the two frontends cannot drift. Nothing is resolved
        here but the chat id: the orchestrator owns the pin, and it answers with
        the text to post whether the request was accepted or refused.
        """
        if not self._accept(update) or not update.message or not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        if not self._orchestrator:
            await update.message.reply_text("Not connected to a session yet.")
            return
        # Through _send_msg rather than reply_text: the reply marks every model
        # name as code, and _send_msg is the path that carries a parse_mode and
        # retries without it when Telegram rejects the markup.
        await self._send_msg(
            chat_id, self._orchestrator.on_model(chat_id, list(ctx.args or []))
        )

    async def _cmd_stop(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Abort the turn running in this chat, and drop what waits behind it.

        The same two sentences Slack's `$stop` posts, because it is the same
        action: a person who stopped a turn learns nothing extra from different
        wording on one platform.
        """
        if not self._accept(update) or not update.message or not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        stopped = False
        if self._orchestrator:
            stopped = await self._orchestrator.abort(chat_id)
        await update.message.reply_text(
            "Stopped the current turn." if stopped else "Nothing was running."
        )

    async def _cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._accept(update) or not update.message or not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        if self._orchestrator:
            busy = self._orchestrator.is_busy(chat_id)
            queued = self._orchestrator.queue_size(chat_id)
            status = "Working..." if busy else "Idle."
            if queued:
                status += f" ({queued} queued)"
            await update.message.reply_text(status)
        else:
            await update.message.reply_text("Idle.")

    # --- Files ---

    def _track_name(self, chat_id: int, user) -> None:
        if user and chat_id not in self._chat_names:
            self._chat_names[chat_id] = user.username or user.first_name or str(chat_id)

    @staticmethod
    def _extract_file(msg) -> tuple[str | None, str | None]:
        if msg.document:
            return msg.document.file_id, msg.document.file_name or "document"
        if msg.photo:
            return msg.photo[-1].file_id, f"photo_{msg.message_id}.jpg"
        return None, None

    async def _save_line(self, chat_id: int, file_id: str, file_name: str) -> str:
        """Save one upload and return its prompt line.

        A full inbox skips the file, not the message: the line says so and
        the caption still reaches the agent.
        """
        try:
            saved = await self._save_file(chat_id, file_id, file_name)
        except InboxQuotaExceeded as exc:
            logger.warning("chat %s: file %s not saved: %s", chat_id, file_name, exc)
            return inbox_full_line(file_name)
        return f"[File saved: {saved.relative_to(saved.parent.parent)}]"

    async def _save_file(self, chat_id: int, file_id: str, file_name: str) -> Path:
        if not self._app:
            raise RuntimeError("App not started")
        workspace = workspace_path(self.workspace_name(chat_id), DATA_DIR)
        workspace.mkdir(parents=True, exist_ok=True)
        dest = inbox_path(workspace, file_name)
        temp_path: Path | None = None
        try:
            tg_file = await self._app.bot.get_file(file_id)
            fd, temp_name = tempfile.mkstemp(prefix=".cotf-download-", dir=workspace)
            os.close(fd)
            temp_path = Path(temp_name)
            await tg_file.download_to_drive(temp_path)
            install_download(temp_path, dest)
        except BaseException:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            # inbox_path reserved dest with an empty placeholder; a failed
            # download must not leave it behind as a phantom upload.
            release_inbox_placeholder(dest)
            raise
        try:
            from claude_on_the_fly.taint import TaintRegistry, taint_mode

            if taint_mode() != "off":
                TaintRegistry().mark(dest, source="attachment:telegram")
        except Exception:
            logger.exception("taint: could not mark attachment %s", dest)
        logger.info("Saved file %s for chat %s", file_name, chat_id)
        return dest

    def _enqueue_media_group(
        self,
        group_id: str,
        chat_id: int,
        file_id: str,
        file_name: str,
        caption: str,
    ) -> None:
        if group_id not in self._media_groups:
            self._media_groups[group_id] = {
                "chat_id": chat_id,
                "files": [],
                "caption": caption,
            }
            task = asyncio.create_task(self._flush_media_group(group_id))
            self._flush_tasks.add(task)
            task.add_done_callback(self._flush_tasks.discard)
        self._media_groups[group_id]["files"].append((file_id, file_name))
        if caption:
            self._media_groups[group_id]["caption"] = caption

    async def _flush_media_group(self, group_id: str) -> None:
        await asyncio.sleep(MEDIA_GROUP_WAIT)
        group = self._media_groups.pop(group_id, None)
        if not group:
            return
        chat_id = group["chat_id"]
        try:
            file_lines = []
            for file_id, file_name in group["files"]:
                file_lines.append(await self._save_line(chat_id, file_id, file_name))
            text = "\n".join(file_lines)
            text += (
                f"\n{group['caption']}"
                if group["caption"]
                else "\nPlease review the uploaded files."
            )
            sender = self._chat_names.get(chat_id, "unknown")
            text = f"{sender_marker(chat_id, sender)} {text}"
            logger.info("chat %s: %s", chat_id, logs.redact(text))
            if self._on_message:
                await self._on_message(chat_id, text)
        except Exception:
            logger.exception("Failed to process media group for chat %s", chat_id)


def main() -> None:
    logs.disable_core_dumps()
    import argparse
    import sys

    from claude_on_the_fly import envfile
    from claude_on_the_fly.heartbeat import (
        InstanceAlreadyClaimed,
        InstanceLockUnavailable,
    )
    from claude_on_the_fly.orchestrator import run
    from claude_on_the_fly.preflight import run_telegram

    parser = argparse.ArgumentParser(prog="claude-telegram")
    parser.add_argument(
        "--migrate-workspaces",
        action="store_true",
        help="fold every old <chat>-<token> directory into the chat's workspace "
        "(dry run unless --apply); stop the daemon first",
    )
    parser.add_argument(
        "--apply", action="store_true", help="with --migrate-workspaces: move"
    )
    args = parser.parse_args()

    sandbox.drop_inherited_turn_env()
    envfile.load_into_process()
    if args.migrate_workspaces:
        raise SystemExit(migrate_workspaces(apply=args.apply))
    token, allowed_user_id = run_telegram()
    frontend = TelegramFrontend(token=token, allowed_user_id=allowed_user_id)
    try:
        asyncio.run(run(frontend, platform="telegram"))
    except (InstanceAlreadyClaimed, InstanceLockUnavailable) as exc:
        # An operator-facing refusal with its remedy in the message, not a
        # traceback. The supervisor already treats exit 2 as a clean refusal.
        sys.stderr.write(f"claude-telegram: {exc}\n")
        raise SystemExit(2) from None


def migrate_workspaces(*, apply: bool) -> int:
    """`claude-telegram --migrate-workspaces`: plan, print, and with `apply` move.
    No token needed: the old names already hold the chat id."""
    from claude_on_the_fly import migration

    plans = migration.plan_telegram(DATA_DIR)
    print(migration.render_plans(plans))
    if not apply:
        print("dry run; add --apply to move")
        return 0
    print(f"moved {migration.apply_plans(plans, DATA_DIR)} directories")
    return 0


if __name__ == "__main__":  # pragma: no cover
    main()
