"""Hardening tests for the Telegram frontend.

Covers the four gaps Slack closed a generation earlier: update_id
dedupe/watermark across restarts, fail-closed authorization config,
chat-type validation, and lossless splitting of over-long replies.
All Telegram API access is faked; nothing here touches the network.
"""

from __future__ import annotations

import json
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_on_the_fly.approvals import ApprovalRequest
from claude_on_the_fly.telegram import MAX_MESSAGE_LENGTH, TelegramFrontend

ALLOWED_ID = 123


@pytest.fixture
def frontend(tmp_path, monkeypatch) -> TelegramFrontend:
    monkeypatch.setattr(
        "claude_on_the_fly.telegram.SESSIONS_FILE",
        tmp_path / "telegram-sessions.json",
    )
    monkeypatch.setattr(
        "claude_on_the_fly.telegram.WATERMARK_FILE",
        tmp_path / "state" / "telegram-update-watermark.json",
    )
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    bot = TelegramFrontend(token="fake-token", allowed_user_id=ALLOWED_ID)
    bot._on_message = AsyncMock()
    return bot


def make_update(
    update_id: int = 1,
    user_id: int = ALLOWED_ID,
    chat_id: int = 1,
    chat_type: str = "private",
    text: str = "hello",
) -> SimpleNamespace:
    message = SimpleNamespace(
        text=text,
        caption=None,
        document=None,
        photo=[],
        media_group_id=None,
        message_id=42,
        reply_text=AsyncMock(),
    )
    return SimpleNamespace(
        update_id=update_id,
        effective_user=SimpleNamespace(id=user_id, username="hoss", first_name="Hoss"),
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        message=message,
        callback_query=None,
    )


# ============================================================
# update_id watermark / dedupe
# ============================================================


class TestUpdateDedupe:
    async def test_same_update_id_second_delivery_dropped(self, frontend):
        await frontend._on_update(make_update(update_id=10), MagicMock())
        await frontend._on_update(make_update(update_id=10), MagicMock())
        frontend._on_message.assert_awaited_once()

    async def test_older_update_id_dropped_newer_processed(self, frontend):
        await frontend._on_update(make_update(update_id=10), MagicMock())
        await frontend._on_update(make_update(update_id=9), MagicMock())
        await frontend._on_update(make_update(update_id=11), MagicMock())
        assert frontend._on_message.await_count == 2

    async def test_watermark_survives_restart(self, frontend, tmp_path):
        await frontend._on_update(make_update(update_id=10), MagicMock())
        frontend._on_message.assert_awaited_once()

        # A fresh frontend over the same state dir is a daemon restart:
        # the redelivered update must not execute again.
        restarted = TelegramFrontend(token="fake-token", allowed_user_id=ALLOWED_ID)
        restarted._on_message = AsyncMock()
        await restarted._on_update(make_update(update_id=10), MagicMock())
        restarted._on_message.assert_not_awaited()
        await restarted._on_update(make_update(update_id=11), MagicMock())
        restarted._on_message.assert_awaited_once()

    async def test_watermark_file_is_0600_and_records_max_id(self, frontend, tmp_path):
        await frontend._on_update(make_update(update_id=10), MagicMock())
        await frontend._on_update(make_update(update_id=12), MagicMock())
        path = tmp_path / "state" / "telegram-update-watermark.json"
        assert json.loads(path.read_text()) == {"update_id": 12}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    async def test_unauthorized_update_does_not_advance_watermark(self, frontend):
        # An unauthorized update claiming the watermark could suppress an
        # operator update queued behind it, so auth runs before the claim.
        await frontend._on_update(make_update(update_id=100, user_id=999), MagicMock())
        await frontend._on_update(make_update(update_id=99), MagicMock())
        frontend._on_message.assert_awaited_once()

    async def test_corrupt_watermark_file_starts_empty(self, frontend, tmp_path):
        path = tmp_path / "state" / "telegram-update-watermark.json"
        path.parent.mkdir(parents=True)
        path.write_text("not json {")
        await frontend._on_update(make_update(update_id=10), MagicMock())
        frontend._on_message.assert_awaited_once()
        assert json.loads(path.read_text()) == {"update_id": 10}

    async def test_command_redelivery_dropped(self, frontend):
        update = make_update(update_id=10)
        await frontend._cmd_status(update, MagicMock())
        await frontend._cmd_status(make_update(update_id=10), MagicMock())
        update.message.reply_text.assert_awaited_once()


# ============================================================
# Fail-closed authorization config
# ============================================================


class TestFailClosedAuthorization:
    @pytest.mark.parametrize("raw", ["not-an-id", "12.5", "0", "-5"])
    def test_invalid_allowed_id_denies_everyone(self, frontend, monkeypatch, raw):
        monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", raw)
        assert frontend._current_allowed_user_id() is None
        assert frontend._allowed(make_update(user_id=ALLOWED_ID)) is False
        assert frontend._allowed(make_update(user_id=456)) is False
        assert frontend._approval_chat() is None
        assert frontend.describe()["allowed_user_id"] == "invalid (denying all)"

    async def test_invalid_edit_does_not_revive_revoked_user(
        self, frontend, monkeypatch
    ):
        # Revoke 123 in favour of 456, then typo the next edit: neither the
        # revoked user nor anyone else is authorized. The old behaviour fell
        # back to the startup value and silently re-authorized 123.
        monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "456")
        assert frontend._allowed(make_update(user_id=ALLOWED_ID)) is False
        assert frontend._allowed(make_update(user_id=456)) is True

        monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "45x6")
        assert frontend._allowed(make_update(user_id=ALLOWED_ID)) is False
        assert frontend._allowed(make_update(user_id=456)) is False

        await frontend._on_update(make_update(update_id=10), MagicMock())
        frontend._on_message.assert_not_awaited()

    async def test_invalid_config_denies_approval_without_posting_card(
        self, frontend, monkeypatch
    ):
        monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "not-an-id")
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()
        request = ApprovalRequest(
            kind="host",
            subject="bash:ls",
            scope="bash:ls",
            detail="run ls",
            ttl_seconds=60,
        )
        assert await frontend.ask_approval(request, chat_id=1) is False
        frontend._app.bot.send_message.assert_not_awaited()


# ============================================================
# Chat type validation
# ============================================================


class TestChatType:
    async def test_private_chat_accepted(self, frontend):
        await frontend._on_update(
            make_update(update_id=10, chat_type="private"), MagicMock()
        )
        frontend._on_message.assert_awaited_once()

    @pytest.mark.parametrize("chat_type", ["group", "supergroup", "channel"])
    async def test_non_private_chat_rejected_even_for_operator(
        self, frontend, chat_type
    ):
        await frontend._on_update(
            make_update(update_id=10, chat_type=chat_type), MagicMock()
        )
        frontend._on_message.assert_not_awaited()
        assert frontend._allowed(make_update(chat_type=chat_type)) is False

    async def test_command_in_group_rejected(self, frontend):
        update = make_update(update_id=10, chat_type="supergroup")
        await frontend._cmd_status(update, MagicMock())
        update.message.reply_text.assert_not_awaited()


# ============================================================
# Lossless splitting of over-long replies
# ============================================================


def capture_sends(frontend) -> list[dict]:
    sent: list[dict] = []

    async def send_message(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(message_id=len(sent))

    frontend._app = MagicMock()
    frontend._app.bot.send_message = AsyncMock(side_effect=send_message)
    return sent


class TestLosslessChunking:
    async def test_very_long_single_line_split_not_truncated(self, frontend):
        sent = capture_sends(frontend)
        # Position-varying content, so a dropped or reordered tail shows.
        text = "".join(str(i % 10) for i in range(MAX_MESSAGE_LENGTH * 2 + 500))
        await frontend._send_chunked(1, text)
        chunks = [call["text"] for call in sent]
        assert len(chunks) == 3
        assert all(len(chunk) <= MAX_MESSAGE_LENGTH for chunk in chunks)
        assert "".join(chunks) == text

    async def test_mixed_lines_and_long_line_preserved(self, frontend):
        sent = capture_sends(frontend)
        text = (
            "intro line\n"
            + "x" * (MAX_MESSAGE_LENGTH + 100)
            + "\n"
            + "y" * 2000
            + "\nTAIL-MARKER"
        )
        await frontend._send_chunked(1, text)
        chunks = [call["text"] for call in sent]
        assert all(len(chunk) <= MAX_MESSAGE_LENGTH for chunk in chunks)
        assert "".join(chunks) == text
        assert chunks[-1].endswith("TAIL-MARKER")

    async def test_markup_only_on_last_chunk_of_long_reply(self, frontend):
        sent = capture_sends(frontend)
        markup = MagicMock()
        await frontend._send_chunked(1, "a" * (MAX_MESSAGE_LENGTH + 1), markup)
        assert len(sent) == 2
        assert "reply_markup" not in sent[0]
        assert sent[-1]["reply_markup"] is markup

    async def test_empty_text_sends_nothing(self, frontend):
        sent = capture_sends(frontend)
        assert await frontend._send_chunked(1, "") is None
        assert await frontend._send_chunked(1, "\n\n") is None
        assert sent == []
