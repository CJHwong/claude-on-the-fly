"""Operator decisions about bots that tagged the agent while unlisted.

An unlisted bot is dropped, because a bot can carry text from outside the
workspace (a webhook, a form, an email bridge). Listing each new automation
in `slack.allowed_senders` by hand meant every one of them failed silently
until someone read the log. Instead the frontend posts one card to the alert
target the first time such a bot tags the agent, and an approver answers it.

The answers live here, in a state file of their own, never in config.yaml:
an automatic rewrite of a hand-edited, commented YAML file would lose the
comments that explain each entry. An "allow" makes the bot a trusted bot with
an implied mention-only policy (unless config.yaml has its own policy for it);
an "ignore" stops the cards. Deleting an entry, or listing the bot in
`slack.blocked_senders`, revokes it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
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

    def decision(self, bot_id: str) -> str | None:
        entry = self._read().get(bot_id)
        return None if entry is None else str(entry["decision"])

    def allowed(self) -> set[str]:
        return {
            bot_id
            for bot_id, entry in self._read().items()
            if entry["decision"] == ALLOW
        }

    def record(self, card: BotCard, decision: str, approver: str) -> None:
        """Store one decision. Atomic: a crash leaves the old file or the new."""
        entries = dict(self._read())
        entries[card.bot_id] = {
            "decision": decision,
            "by": approver,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "app_id": card.app_id,
            "name": card.name,
            "channel": card.channel,
        }
        staging = self._path.with_name(self._path.name + ".tmp")
        write_private_text(staging, json.dumps(entries, indent=2, sort_keys=True))
        os.replace(staging, self._path)
        self._stamp = None


def replay_is_fresh(event: dict, now: float | None = None) -> bool:
    """Whether the post that raised a card is young enough to answer."""
    try:
        posted = float(str(event.get("ts", "")))
    except ValueError:
        return False
    current = time.time() if now is None else now
    return 0 <= current - posted < REPLAY_MAX_AGE_SECONDS


def card_headline(card: BotCard) -> str:
    app = f", app {card.app_id}" if card.app_id else ""
    return (
        f"Bot {card.name or 'unnamed'} ({card.bot_id}{app}) tagged me and was ignored"
    )


def card_context(card: BotCard, permalink: str) -> str:
    """Where the post is, as mrkdwn: only Slack-issued ids and links go in."""
    parts = []
    if re.fullmatch(r"[CDG][A-Z0-9]+", card.channel):
        parts.append(f"Posted in <#{card.channel}>.")
    if re.fullmatch(r"https://[^\s<>|]+", permalink):
        parts.append(f"<{permalink}|Open the post>")
    return " ".join(parts)


def card_blocks(card: BotCard, excerpt: str, permalink: str, nonce: str) -> list:
    """The card. Bot-chosen text goes in plain_text so it cannot style the ask."""
    blocks: list[dict] = [
        {
            "type": "section",
            "text": {"type": "plain_text", "text": card_headline(card)},
        },
        {
            "type": "section",
            "text": {"type": "plain_text", "text": excerpt or "(no text)"},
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
    if decision == ALLOW:
        return f"Bot {card.bot_id}: allowed by <@{approver}> (only when it tags me)"
    return f"Bot {card.bot_id}: ignored by <@{approver}>"
