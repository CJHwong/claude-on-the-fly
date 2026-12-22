"""Operator decisions about bots that tagged the agent while unlisted.

An unlisted bot is dropped, because a bot can carry text from outside the
workspace (a webhook, a form, an email bridge). Listing each new automation
in `slack.allowed_senders` by hand meant every one of them failed silently
until someone read the log. Instead the frontend posts one card to the alert
target the first time such a bot tags the agent, and an approver answers it.

The answers live here, in a state file of their own, never in config.yaml:
an automatic rewrite of a hand-edited, commented YAML file would lose the
comments that explain each entry. An "allow" makes the bot a trusted bot
under a mention-only ceiling: a `slack.bot_policies` entry written for it
while it was unlisted is narrowed to that ceiling (never activated as
written) until the operator lists the bot in `slack.allowed_senders`.
An "ignore" stops the cards and wins over `slack.unlisted_bots: allow`.
Deleting an entry, or listing the bot in `slack.blocked_senders`, revokes
an allow; `slack.bot_approval_expiry_days` (0, the default, is never)
bounds how long an allow lasts before a fresh card asks again.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_on_the_fly.logs import write_private_text

logger = logging.getLogger(__name__)

STATE_NAME = "slack-bot-approvals.json"
ALLOW = "allow"
IGNORE = "ignore"
DECISIONS = frozenset({ALLOW, IGNORE})
ALLOW_ACTION_ID = "cotf-bot-allow"
IGNORE_ACTION_ID = "cotf-bot-ignore"
# The policy an allowed bot gets when config.yaml names none: it reaches the
# agent only by tagging it, the same rule operators write for workflows.
IMPLIED_POLICY = {"mode": "selective", "process_if": ["explicitly_mentions_agent"]}
# Replay of the post that raised the card stops at a day, the same window
# catch-up uses (`slack_watermarks.DEFAULT_MAX_AGE_SECONDS`).
REPLAY_MAX_AGE_SECONDS = 24 * 3600.0
EXCERPT_CHARS = 300
# The scope an approver is actually granting, stated on the card itself:
# workspace-wide and (by default) permanent is a bigger grant than the
# one post in front of them suggests.
DEFAULT_SCOPE = (
    "Allow applies in every channel, only when the bot tags me, with no "
    "$ commands. It lasts until revoked (delete its entry in "
    "state/slack-bot-approvals.json, or list it in slack.blocked_senders) "
    "or until slack.bot_approval_expiry_days runs out, if set."
)


def approval_expiry_days() -> int | None:
    """`slack.bot_approval_expiry_days`: 0/absent is never, None is invalid.

    Read live, like the decisions themselves. An invalid value is not
    read as "never": the operator wrote a bound and got its spelling
    wrong, so allows are not honoured until it parses -- the same
    fail-closed reading an invalid bot policy gets.
    """
    from claude_on_the_fly import settings

    raw = settings.value("slack.bot_approval_expiry_days")
    if raw is None:
        return 0
    text = str(raw).strip()
    if not text:
        return 0
    return int(text) if text.isdecimal() else None


@dataclass
class BotCard:
    """One open card: what it asks about and where it was posted."""

    bot_id: str
    app_id: str
    name: str
    channel: str
    event: dict
    card_channel: str = ""
    card_ts: str = ""
    # Monotonic creation time, for the open-card TTL the frontend
    # enforces: a card nobody answered must not hold its bot's slot (or
    # stay clickable) forever.
    created_at: float = field(default_factory=time.monotonic)


class BotApprovals:
    """The decision file, re-read when it changes on disk."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stamp: tuple[int, int] | None = None
        self._entries: dict[str, dict] = {}

    def _read(self) -> dict[str, dict]:
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            self._stamp, self._entries = None, {}
            return self._entries
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp == self._stamp:
            return self._entries
        self._stamp, self._entries = stamp, self._parse()
        return self._entries

    def _parse(self) -> dict[str, dict]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # Unreadable means no allow: a bot gets in only on a decision
            # this process can read back.
            logger.error("slack: cannot read %s, ignoring it: %s", self._path, exc)
            return {}
        if not isinstance(raw, dict):
            logger.error("slack: %s is not a JSON object, ignoring it", self._path)
            return {}
        return {
            str(bot_id): entry
            for bot_id, entry in raw.items()
            if isinstance(entry, dict) and entry.get("decision") in DECISIONS
        }

    def _expired(self, entry: dict) -> bool:
        """Whether an allow entry has outlived the configured expiry."""
        if entry.get("decision") != ALLOW:
            return False
        days = approval_expiry_days()
        if days is None:
            logger.error(
                "slack: slack.bot_approval_expiry_days is invalid; "
                "bot allows are not honoured until it parses"
            )
            return True
        if days == 0:
            return False
        try:
            decided = datetime.fromisoformat(str(entry.get("at", "")))
        except ValueError:
            # An allow whose age cannot be proved does not get the
            # benefit of an expiry the operator configured.
            return True
        if decided.tzinfo is None:
            decided = decided.replace(tzinfo=UTC)
        return datetime.now(UTC) - decided > timedelta(days=days)

    def decision(self, bot_id: str) -> str | None:
        entry = self._read().get(bot_id)
        if entry is None or self._expired(entry):
            return None
        return str(entry["decision"])

    def allowed(self) -> set[str]:
        return {
            bot_id
            for bot_id, entry in self._read().items()
            if entry["decision"] == ALLOW and not self._expired(entry)
        }

    def entries(self) -> dict[str, dict]:
        """Every recorded decision, for doctor: who, when, expired or not."""
        return {
            bot_id: {**entry, "expired": self._expired(entry)}
            for bot_id, entry in self._read().items()
        }

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """Exclusive flock over one record's read-modify-write.

        Two approvers answering two cards at once used to race the same
        fixed staging name and the same read: one decision could
        overwrite the other. The lock file is never renamed, so the
        flock always covers the same inode.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self._path.with_name(self._path.name + ".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass  # no flock on this platform/filesystem: best effort
            yield
        finally:
            os.close(fd)

    def record(self, card: BotCard, decision: str, approver: str) -> None:
        """Store one decision. Atomic: a crash leaves the old file or the new."""
        with self._locked():
            self._stamp = None  # re-read under the lock, not a stale cache
            entries = dict(self._read())
            entries[card.bot_id] = {
                "decision": decision,
                "by": approver,
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "app_id": card.app_id,
                "name": card.name,
                "channel": card.channel,
            }
            staging = self._path.with_name(
                f"{self._path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            )
            try:
                write_private_text(
                    staging, json.dumps(entries, indent=2, sort_keys=True)
                )
                os.replace(staging, self._path)
            except BaseException:
                with contextlib.suppress(OSError):
                    staging.unlink()
                raise
            self._stamp = None


def replay_is_fresh(event: dict, now: float | None = None) -> bool:
    """Whether the post that raised a card is young enough to answer."""
    try:
        posted = float(str(event.get("ts", "")))
    except ValueError:
        return False
    current = time.time() if now is None else now
    return 0 <= current - posted < REPLAY_MAX_AGE_SECONDS


def _plain(value: str) -> str:
    """Bot-chosen text with Slack markup taken out of it.

    The headline doubles as the message's fallback `text`, which Slack
    parses as mrkdwn even when the blocks render as plain_text: a bot
    named `<!channel>` would ping the alert channel from its own card.
    Angle brackets and controls go; the name stays recognisable.
    """
    cleaned = re.sub(r"[<>\x00-\x1f\x7f]", "", value).strip()
    return cleaned


def card_headline(card: BotCard) -> str:
    app_id = _plain(card.app_id)
    app = f", app {app_id}" if app_id else ""
    name = _plain(card.name) or "unnamed"
    return f"Bot {name} ({_plain(card.bot_id)}{app}) tagged me and was ignored"


def card_context(card: BotCard, permalink: str) -> str:
    """Where the post is, as mrkdwn: only Slack-issued ids and links go in."""
    parts = []
    if re.fullmatch(r"[CDG][A-Z0-9]+", card.channel):
        parts.append(f"Posted in <#{card.channel}>.")
    if re.fullmatch(r"https://[^\s<>|]+", permalink):
        parts.append(f"<{permalink}|Open the post>")
    return " ".join(parts)


def card_blocks(
    card: BotCard,
    excerpt: str,
    permalink: str,
    nonce: str,
    scope: str = DEFAULT_SCOPE,
) -> list:
    """The card. Bot-chosen text goes in plain_text so it cannot style the ask.

    `scope` states the grant being asked for -- its reach, its policy
    ceiling, its lifetime -- in plain_text like the rest: an approver
    deciding from the one post in front of them must not have to guess
    that the answer is workspace-wide and permanent.
    """
    blocks: list[dict] = [
        {
            "type": "section",
            "text": {"type": "plain_text", "text": card_headline(card)},
        },
        {
            "type": "section",
            "text": {"type": "plain_text", "text": excerpt or "(no text)"},
        },
        {
            "type": "section",
            "text": {"type": "plain_text", "text": _plain(scope) or DEFAULT_SCOPE},
        },
    ]
    context = card_context(card, permalink)
    if context:
        blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": context}]}
        )
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": "Allow (only when it tags me)",
                    },
                    "style": "primary",
                    "action_id": ALLOW_ACTION_ID,
                    "value": nonce,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Ignore"},
                    "action_id": IGNORE_ACTION_ID,
                    "value": nonce,
                },
            ],
        }
    )
    return blocks


def decided_text(card: BotCard, decision: str, approver: str) -> str:
    bot_id = _plain(card.bot_id)
    if decision == ALLOW:
        days = approval_expiry_days()
        lifetime = (
            f"expires in {days} day(s)"
            if days
            else "no expiry; revoke via state/slack-bot-approvals.json "
            "or slack.blocked_senders"
        )
        return (
            f"Bot {bot_id}: allowed by <@{approver}> (only when it tags me, "
            f"every channel, no $ commands; {lifetime})"
        )
    return f"Bot {bot_id}: ignored by <@{approver}>"
