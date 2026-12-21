"""Tests for the Telegram frontend."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import BadRequest

from claude_on_the_fly.agent import Response
from claude_on_the_fly.protocol import Frontend
from claude_on_the_fly.telegram import (
    MAX_MESSAGE_LENGTH,
    SUGGESTION_LABEL_CAP,
    SUGGESTION_SPENT_CAP,
    TelegramFrontend,
)


@pytest.fixture
def frontend(tmp_path, monkeypatch) -> TelegramFrontend:
    # Isolate the session-persistence file so /new doesn't write real state.
    monkeypatch.setattr(
        "claude_on_the_fly.telegram.SESSIONS_FILE",
        tmp_path / "telegram-sessions.json",
    )
    return TelegramFrontend(token="fake-token", allowed_user_id=123)


# --- Helpers to build mock Telegram objects ---


def make_user(
    user_id: int = 123, username: str | None = "hoss", first_name: str | None = "Hoss"
) -> MagicMock:
    user = MagicMock()
    user.id = user_id
    user.username = username
    user.first_name = first_name
    return user


def make_update(
    user_id: int = 123,
    chat_id: int = 1,
    text: str = "hello",
    username: str | None = "hoss",
    first_name: str | None = "Hoss",
    has_message: bool = True,
) -> MagicMock:
    update = MagicMock()
    user = make_user(user_id=user_id, username=username, first_name=first_name)
    update.effective_user = user
    chat = MagicMock()
    chat.id = chat_id
    update.effective_chat = chat
    if has_message:
        msg = MagicMock()
        msg.text = text
        msg.reply_text = AsyncMock()
        update.message = msg
    else:
        update.message = None
    return update


def make_message(
    text: str | None = None,
    caption: str | None = None,
    document: MagicMock | None = None,
    photo: list | None = None,
    message_id: int = 42,
) -> MagicMock:
    msg = MagicMock()
    msg.text = text
    msg.caption = caption
    msg.document = document
    msg.photo = photo
    msg.message_id = message_id
    return msg


# ============================================================
# workspace_name
# ============================================================


class TestWorkspaceName:
    def test_known_chat(self, frontend: TelegramFrontend) -> None:
        frontend._chat_names[1] = "hoss"
        assert frontend.workspace_name(1) == "telegram/1"

    def test_unknown_chat_uses_id(self, frontend: TelegramFrontend) -> None:
        assert frontend.workspace_name(999) == "telegram/999"

    def test_no_session_token_no_suffix(self, frontend: TelegramFrontend) -> None:
        frontend._chat_names[1] = "hoss"
        assert frontend.workspace_name(1) == "telegram/1"

    def test_session_token_does_not_change_the_directory(
        self, frontend: TelegramFrontend
    ) -> None:
        """`/new` is a new session in the same directory, not a new directory."""
        frontend._chat_names[1] = "hoss"
        frontend._session_tokens[1] = "20260606-123412"
        assert frontend.workspace_name(1) == "telegram/1"

    def test_legacy_workspace_is_the_pinned_tokens_old_directory(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._session_tokens[5] = "20260606-090000"
        assert frontend.legacy_workspace(5) == (
            "telegram/5-20260606-090000",
            "20260606-090000",
        )

    def test_no_token_means_no_legacy_workspace(
        self, frontend: TelegramFrontend
    ) -> None:
        assert frontend.legacy_workspace(5) is None


# ============================================================
# display_label
# ============================================================


class TestDisplayLabel:
    def test_names_the_person_in_the_chat(self, frontend: TelegramFrontend) -> None:
        frontend._chat_names[1] = "hoss"
        assert frontend.display_label(1) == "telegram/1 hoss"

    def test_falls_back_to_the_id_alone(self, frontend: TelegramFrontend) -> None:
        """A chat with no message seen yet, and one whose sender has neither a
        username nor a first name (their chat id is stored as the name)."""
        frontend._chat_names[2] = "2"
        assert frontend.display_label(1) == "telegram/1"
        assert frontend.display_label(2) == "telegram/2"


# ============================================================
# sender_name
# ============================================================


class TestSenderName:
    def test_known_sender(self, frontend: TelegramFrontend) -> None:
        frontend._chat_names[1] = "hoss"
        assert frontend.sender_name(1) == "hoss"

    def test_unknown_sender(self, frontend: TelegramFrontend) -> None:
        assert frontend.sender_name(999) == "unknown"


# ============================================================
# channel_context
# ============================================================


class TestChannelContext:
    def test_always_dm(self, frontend: TelegramFrontend) -> None:
        assert frontend.channel_context(1) == "dm"
        assert frontend.channel_context(999) == "dm"


# ============================================================
# persona_source
# ============================================================


class TestPersonaSource:
    def test_keyed_by_chat_id(self, frontend: TelegramFrontend, tmp_path: Path) -> None:
        persona = tmp_path / "private.md"
        with patch(
            "claude_on_the_fly.telegram.persona_for", return_value=persona
        ) as resolve:
            assert frontend.persona_source(123456789) == persona
        assert resolve.call_args.args == ("telegram", ("123456789",))

    def test_none_falls_back_to_the_root_persona(
        self, frontend: TelegramFrontend
    ) -> None:
        with patch("claude_on_the_fly.telegram.persona_for", return_value=None):
            assert frontend.persona_source(1) is None


# ============================================================
# set_orchestrator
# ============================================================


class TestSetOrchestrator:
    def test_accepts_orchestrator(self, frontend: TelegramFrontend) -> None:
        from claude_on_the_fly.orchestrator import Orchestrator

        orch = MagicMock(spec=Orchestrator)
        frontend.set_orchestrator(orch)
        assert frontend._orchestrator is orch

    def test_rejects_non_orchestrator(self, frontend: TelegramFrontend) -> None:
        with pytest.raises(TypeError, match="Expected Orchestrator"):
            frontend.set_orchestrator("not an orchestrator")


# ============================================================
# _send_chunked
# ============================================================


class TestSendChunked:
    async def test_single_chunk(self, frontend: TelegramFrontend) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        await frontend._send_chunked(1, "short message")

        frontend._app.bot.send_message.assert_called_once_with(
            chat_id=1, text="short message", parse_mode="Markdown"
        )

    async def test_multiple_chunks_split_on_lines(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        # Build text that exceeds MAX_MESSAGE_LENGTH with multiple lines
        line = "x" * 2000
        text = f"{line}\n{line}\n{line}"

        await frontend._send_chunked(1, text)

        calls = frontend._app.bot.send_message.call_args_list
        assert len(calls) >= 2
        # Each chunk should be at most MAX_MESSAGE_LENGTH
        for call in calls:
            sent_text = call.kwargs.get("text", call.args[0] if call.args else "")
            assert len(sent_text) <= MAX_MESSAGE_LENGTH

    async def test_very_long_single_line_split_losslessly(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        long_line = "a" * (MAX_MESSAGE_LENGTH + 500)
        await frontend._send_chunked(1, long_line)

        calls = frontend._app.bot.send_message.call_args_list
        assert len(calls) == 2
        sent = "".join(c.kwargs.get("text", "") for c in calls)
        assert sent == long_line  # lossless split, never truncation

    async def test_last_chunk_carries_reply_markup(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()
        markup = MagicMock()

        await frontend._send_chunked(1, "short message", markup)

        frontend._app.bot.send_message.assert_called_once_with(
            chat_id=1,
            text="short message",
            parse_mode="Markdown",
            reply_markup=markup,
        )

    async def test_multiple_chunks_markup_only_on_last(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()
        markup = MagicMock()

        line = "x" * 2000
        text = f"{line}\n{line}\n{line}"
        await frontend._send_chunked(1, text, markup)

        calls = frontend._app.bot.send_message.call_args_list
        assert len(calls) >= 2
        for call in calls[:-1]:
            assert "reply_markup" not in call.kwargs
        assert calls[-1].kwargs.get("reply_markup") is markup


# ============================================================
# _send_msg
# ============================================================


class TestSendMsg:
    async def test_sends_markdown(self, frontend: TelegramFrontend) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        await frontend._send_msg(1, "hello")

        frontend._app.bot.send_message.assert_called_once_with(
            chat_id=1, text="hello", parse_mode="Markdown"
        )

    async def test_includes_reply_markup_when_given(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()
        markup = MagicMock()

        await frontend._send_msg(1, "hello", markup)

        frontend._app.bot.send_message.assert_called_once_with(
            chat_id=1,
            text="hello",
            parse_mode="Markdown",
            reply_markup=markup,
        )

    async def test_fallback_plain_text_on_bad_request(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock(
            side_effect=[BadRequest("bad markdown"), None]
        )

        await frontend._send_msg(1, "**broken")

        assert frontend._app.bot.send_message.call_count == 2
        second_call = frontend._app.bot.send_message.call_args_list[1]
        assert second_call == ((), {"chat_id": 1, "text": "**broken"})

    async def test_raises_when_app_not_started(
        self, frontend: TelegramFrontend
    ) -> None:
        with pytest.raises(RuntimeError, match="App not started"):
            await frontend._send_msg(1, "hello")


# ============================================================
# _send_attachments
# ============================================================


class TestSendAttachments:
    async def test_image_goes_to_send_photo(
        self, frontend: TelegramFrontend, tmp_path: Path
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_photo = AsyncMock()
        frontend._app.bot.send_document = AsyncMock()
        img = tmp_path / "chart.png"
        img.write_bytes(b"png")

        await frontend._send_attachments(1, [img])

        frontend._app.bot.send_photo.assert_awaited_once()
        frontend._app.bot.send_document.assert_not_awaited()

    async def test_svg_goes_to_send_document_not_photo(
        self, frontend: TelegramFrontend, tmp_path: Path
    ) -> None:
        # image/svg+xml is an image MIME but Telegram can't rasterize it.
        frontend._app = MagicMock()
        frontend._app.bot.send_photo = AsyncMock()
        frontend._app.bot.send_document = AsyncMock()
        svg = tmp_path / "cat.svg"
        svg.write_text("<svg/>")

        await frontend._send_attachments(1, [svg])

        frontend._app.bot.send_document.assert_awaited_once()
        frontend._app.bot.send_photo.assert_not_awaited()

    async def test_photo_rejection_falls_back_to_document(
        self, frontend: TelegramFrontend, tmp_path: Path
    ) -> None:
        # Telegram rejects a raster as a photo (e.g. Image_process_failed);
        # we must still deliver it as a document, not drop it.
        frontend._app = MagicMock()
        frontend._app.bot.send_photo = AsyncMock(
            side_effect=BadRequest("Image_process_failed")
        )
        frontend._app.bot.send_document = AsyncMock()
        img = tmp_path / "chart.png"
        img.write_bytes(b"png")

        await frontend._send_attachments(1, [img])

        frontend._app.bot.send_photo.assert_awaited_once()
        frontend._app.bot.send_document.assert_awaited_once()
        assert (
            frontend._app.bot.send_document.call_args.kwargs["filename"] == "chart.png"
        )

    async def test_non_image_goes_to_send_document(
        self, frontend: TelegramFrontend, tmp_path: Path
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_photo = AsyncMock()
        frontend._app.bot.send_document = AsyncMock()
        doc = tmp_path / "report.csv"
        doc.write_text("data")

        await frontend._send_attachments(1, [doc])

        frontend._app.bot.send_document.assert_awaited_once()
        assert (
            frontend._app.bot.send_document.call_args.kwargs["filename"] == "report.csv"
        )
        frontend._app.bot.send_photo.assert_not_awaited()

    async def test_failure_logged_and_loop_continues(
        self, frontend: TelegramFrontend, tmp_path: Path
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_document = AsyncMock(
            side_effect=[Exception("boom"), None]
        )
        first = tmp_path / "a.csv"
        first.write_text("x")
        second = tmp_path / "b.csv"
        second.write_text("y")

        await frontend._send_attachments(1, [first, second])
        # Both attempted despite the first failing; no exception propagates.
        assert frontend._app.bot.send_document.await_count == 2

    async def test_noop_when_no_app(
        self, frontend: TelegramFrontend, tmp_path: Path
    ) -> None:
        frontend._app = None
        # Should not raise.
        await frontend._send_attachments(1, [tmp_path / "x.txt"])


# ============================================================
# _allowed
# ============================================================


class TestAllowed:
    def test_matching_user(self, frontend: TelegramFrontend) -> None:
        update = make_update(user_id=123)
        assert frontend._allowed(update) is True

    def test_non_matching_user(self, frontend: TelegramFrontend) -> None:
        update = make_update(user_id=999)
        assert frontend._allowed(update) is False

    def test_no_effective_user(self, frontend: TelegramFrontend) -> None:
        update = MagicMock()
        update.effective_user = None
        assert frontend._allowed(update) is False

    def test_authorization_id_reloads_immediately(
        self, frontend: TelegramFrontend, operator_settings
    ) -> None:
        operator_settings.write_text("telegram:\n  allowed_user_id: 456\n")
        assert frontend._allowed(make_update(user_id=123)) is False
        assert frontend._allowed(make_update(user_id=456)) is True
        assert frontend._approval_chat() == 456


# ============================================================
# _extract_file
# ============================================================


class TestExtractFile:
    def test_document_with_name(self) -> None:
        doc = MagicMock()
        doc.file_id = "doc123"
        doc.file_name = "report.pdf"
        msg = make_message(document=doc)

        file_id, file_name = TelegramFrontend._extract_file(msg)
        assert file_id == "doc123"
        assert file_name == "report.pdf"

    def test_document_without_name(self) -> None:
        doc = MagicMock()
        doc.file_id = "doc456"
        doc.file_name = None
        msg = make_message(document=doc)

        file_id, file_name = TelegramFrontend._extract_file(msg)
        assert file_id == "doc456"
        assert file_name == "document"

    def test_photo(self) -> None:
        photo_obj = MagicMock()
        photo_obj.file_id = "photo789"
        msg = make_message(photo=[MagicMock(), photo_obj], message_id=42)
        # photo is falsy if empty list, truthy if non-empty
        msg.document = None

        file_id, file_name = TelegramFrontend._extract_file(msg)
        assert file_id == "photo789"
        assert file_name == "photo_42.jpg"

    def test_text_only(self) -> None:
        msg = make_message(text="just text")
        msg.document = None
        msg.photo = []

        file_id, file_name = TelegramFrontend._extract_file(msg)
        assert file_id is None
        assert file_name is None


# ============================================================
# _enqueue_media_group
# ============================================================


class TestEnqueueMediaGroup:
    @staticmethod
    def _dropped_task():
        """A `create_task` stand-in that closes the coroutine it is handed.

        Patching `create_task` with a bare mock leaves the coroutine built and
        never run, which Python reports as "coroutine ... was never awaited" --
        against whichever test happens to be running when the collector gets to
        it, not this one. Closing it is what a real scheduler's absence should
        look like, and it keeps the warning from masking a genuine leak later.
        """

        def close_it(coro):
            coro.close()
            return MagicMock()

        return close_it

    def test_first_file_creates_group_and_schedules_flush(
        self, frontend: TelegramFrontend
    ) -> None:
        with patch(
            "claude_on_the_fly.telegram.asyncio.create_task",
            side_effect=self._dropped_task(),
        ) as mock_task:
            frontend._enqueue_media_group("grp1", 1, "fid1", "a.jpg", "caption")

        assert "grp1" in frontend._media_groups
        assert frontend._media_groups["grp1"]["chat_id"] == 1
        assert frontend._media_groups["grp1"]["files"] == [("fid1", "a.jpg")]
        assert frontend._media_groups["grp1"]["caption"] == "caption"
        mock_task.assert_called_once()

    def test_subsequent_files_append(self, frontend: TelegramFrontend) -> None:
        with patch(
            "claude_on_the_fly.telegram.asyncio.create_task",
            side_effect=self._dropped_task(),
        ):
            frontend._enqueue_media_group("grp1", 1, "fid1", "a.jpg", "cap")

        # Second file should not create_task again
        with patch(
            "claude_on_the_fly.telegram.asyncio.create_task",
            side_effect=self._dropped_task(),
        ) as mock_task:
            frontend._enqueue_media_group("grp1", 1, "fid2", "b.jpg", "")

        mock_task.assert_not_called()
        assert len(frontend._media_groups["grp1"]["files"]) == 2

    def test_caption_captured_from_any_file(self, frontend: TelegramFrontend) -> None:
        with patch(
            "claude_on_the_fly.telegram.asyncio.create_task",
            side_effect=self._dropped_task(),
        ):
            frontend._enqueue_media_group("grp1", 1, "fid1", "a.jpg", "")
            frontend._enqueue_media_group("grp1", 1, "fid2", "b.jpg", "late caption")

        assert frontend._media_groups["grp1"]["caption"] == "late caption"


# ============================================================
# _track_name
# ============================================================


class TestTrackName:
    def test_sets_name_on_first_call(self, frontend: TelegramFrontend) -> None:
        user = make_user(username="hoss")
        frontend._track_name(1, user)
        assert frontend._chat_names[1] == "hoss"

    def test_does_not_overwrite(self, frontend: TelegramFrontend) -> None:
        frontend._chat_names[1] = "original"
        user = make_user(username="new_name")
        frontend._track_name(1, user)
        assert frontend._chat_names[1] == "original"

    def test_falls_back_to_first_name(self, frontend: TelegramFrontend) -> None:
        user = make_user(username=None, first_name="Hoss")
        frontend._track_name(1, user)
        assert frontend._chat_names[1] == "Hoss"

    def test_falls_back_to_chat_id(self, frontend: TelegramFrontend) -> None:
        user = make_user(username=None, first_name=None)
        frontend._track_name(42, user)
        assert frontend._chat_names[42] == "42"

    def test_none_user_ignored(self, frontend: TelegramFrontend) -> None:
        frontend._track_name(1, None)
        assert 1 not in frontend._chat_names


# ============================================================
# _cmd_new
# ============================================================


class TestCmdNew:
    async def test_mints_unique_timestamp_token(
        self, frontend: TelegramFrontend
    ) -> None:
        update = make_update(chat_id=1)
        await frontend._cmd_new(update, MagicMock())

        token = frontend._session_tokens[1]
        # YYYYMMDD-HHMMSS — unique and sortable, no disk scan or counter.
        assert re.fullmatch(r"\d{8}-\d{6}", token)
        # The token seeds the session uuid; the directory stays the chat's.
        frontend._chat_names[1] = "hoss"
        assert frontend.workspace_name(1) == "telegram/1"
        assert frontend.legacy_workspace(1) == (f"telegram/1-{token}", token)

    async def test_pushes_token_to_orchestrator_in_step(
        self, frontend: TelegramFrontend
    ) -> None:
        orch = MagicMock()
        orch.set_session_token = MagicMock()
        frontend._orchestrator = orch

        await frontend._cmd_new(make_update(chat_id=5), MagicMock())

        # The session UUID must use the same token as the workspace suffix.
        orch.set_session_token.assert_called_once_with(5, frontend._session_tokens[5])

    async def test_token_does_not_depend_on_disk(
        self, frontend: TelegramFrontend, monkeypatch
    ) -> None:
        # Pruning workspaces can't make /new collide: the token is time-based,
        # not max-of-disk+1. Freeze the minter and confirm the suffix is the
        # token regardless of what's on disk.
        monkeypatch.setattr(frontend, "_mint_session_token", lambda: "20260606-120000")
        frontend._chat_names[9] = "hoss"

        await frontend._cmd_new(make_update(chat_id=9), MagicMock())

        assert frontend._session_tokens[9] == "20260606-120000"
        assert frontend.workspace_name(9) == "telegram/9"

    async def test_replies_with_session_token(self, frontend: TelegramFrontend) -> None:
        update = make_update(chat_id=1)
        await frontend._cmd_new(update, MagicMock())

        token = frontend._session_tokens[1]
        update.message.reply_text.assert_called_once_with(f"New session ({token}).")

    async def test_ignores_unauthorized_user(self, frontend: TelegramFrontend) -> None:
        update = make_update(user_id=999, chat_id=1)
        ctx = MagicMock()

        await frontend._cmd_new(update, ctx)

        update.message.reply_text.assert_not_called()


class TestSessionPersistence:
    """A /new session survives a daemon restart instead of snapping back to
    the base session."""

    async def test_new_persists_token_to_disk(
        self, frontend: TelegramFrontend, tmp_path
    ) -> None:
        await frontend._cmd_new(make_update(chat_id=7), MagicMock())

        saved = json.loads((tmp_path / "telegram-sessions.json").read_text())
        assert saved == {"7": frontend._session_tokens[7]}

    def test_load_restores_token_and_pushes_to_orchestrator(
        self, frontend: TelegramFrontend, tmp_path
    ) -> None:
        (tmp_path / "telegram-sessions.json").write_text('{"7": "20260606-120000"}')
        orch = MagicMock()
        orch.set_session_token = MagicMock()
        frontend._orchestrator = orch

        frontend._load_sessions()

        # Resumes the previous session, not base; UUID kept in step via orch.
        assert frontend._session_tokens[7] == "20260606-120000"
        orch.set_session_token.assert_called_once_with(7, "20260606-120000")
        frontend._chat_names[7] = "hoss"
        assert frontend.legacy_workspace(7) == (
            "telegram/7-20260606-120000",
            "20260606-120000",
        )

    def test_load_missing_file_is_noop(self, frontend: TelegramFrontend) -> None:
        # Fresh install: no file yet, no crash, no tokens (base session).
        frontend._load_sessions()
        assert frontend._session_tokens == {}


# ============================================================
# _cmd_status
# ============================================================


class TestCmdStatus:
    async def test_shows_working_when_busy(self, frontend: TelegramFrontend) -> None:
        orch = MagicMock()
        orch.is_busy.return_value = True
        orch.queue_size.return_value = 0
        frontend._orchestrator = orch

        update = make_update(chat_id=1)
        ctx = MagicMock()

        await frontend._cmd_status(update, ctx)

        update.message.reply_text.assert_called_once_with("Working...")

    async def test_shows_idle_when_not_busy(self, frontend: TelegramFrontend) -> None:
        orch = MagicMock()
        orch.is_busy.return_value = False
        orch.queue_size.return_value = 0
        frontend._orchestrator = orch

        update = make_update(chat_id=1)
        ctx = MagicMock()

        await frontend._cmd_status(update, ctx)

        update.message.reply_text.assert_called_once_with("Idle.")

    async def test_shows_queue_count(self, frontend: TelegramFrontend) -> None:
        orch = MagicMock()
        orch.is_busy.return_value = True
        orch.queue_size.return_value = 3
        frontend._orchestrator = orch

        update = make_update(chat_id=1)
        ctx = MagicMock()

        await frontend._cmd_status(update, ctx)

        update.message.reply_text.assert_called_once_with("Working... (3 queued)")

    async def test_idle_without_orchestrator(self, frontend: TelegramFrontend) -> None:
        update = make_update(chat_id=1)
        ctx = MagicMock()

        await frontend._cmd_status(update, ctx)

        update.message.reply_text.assert_called_once_with("Idle.")

    async def test_ignores_unauthorized_user(self, frontend: TelegramFrontend) -> None:
        update = make_update(user_id=999, chat_id=1)
        ctx = MagicMock()

        await frontend._cmd_status(update, ctx)

        update.message.reply_text.assert_not_called()


# ============================================================
# start
# ============================================================


class TestStart:
    async def test_registers_handlers_and_starts_polling(self) -> None:
        frontend = TelegramFrontend(token="fake-token", allowed_user_id=123)
        on_message = AsyncMock()

        mock_updater = MagicMock()
        mock_updater.start_polling = AsyncMock()

        mock_app = MagicMock()
        mock_app.initialize = AsyncMock()
        mock_app.start = AsyncMock()
        mock_app.updater = mock_updater
        mock_app.add_handler = MagicMock()

        mock_builder = MagicMock()
        mock_builder.token.return_value = mock_builder
        mock_builder.build.return_value = mock_app

        with patch("claude_on_the_fly.telegram.Application") as MockApp:
            MockApp.builder.return_value = mock_builder
            await frontend.start(on_message)

        assert frontend._on_message is on_message
        assert frontend._app is mock_app
        # 5 commands, 2 message handlers, 3 callback queries
        # (approval + suggestion + spent-suggestion)
        assert mock_app.add_handler.call_count == 10
        mock_app.initialize.assert_awaited_once()
        mock_app.start.assert_awaited_once()
        mock_updater.start_polling.assert_awaited_once()

    async def test_raises_when_no_updater(self) -> None:
        frontend = TelegramFrontend(token="fake-token", allowed_user_id=123)

        mock_app = MagicMock()
        mock_app.initialize = AsyncMock()
        mock_app.start = AsyncMock()
        mock_app.updater = None
        mock_app.add_handler = MagicMock()

        mock_builder = MagicMock()
        mock_builder.token.return_value = mock_builder
        mock_builder.build.return_value = mock_app

        with patch("claude_on_the_fly.telegram.Application") as MockApp:
            MockApp.builder.return_value = mock_builder
            with pytest.raises(RuntimeError, match="Application has no updater"):
                await frontend.start(AsyncMock())


# ============================================================
# stop
# ============================================================


class TestStop:
    async def test_stops_updater_app_and_shuts_down(
        self, frontend: TelegramFrontend
    ) -> None:
        mock_updater = MagicMock()
        mock_updater.stop = AsyncMock()

        mock_app = MagicMock()
        mock_app.updater = mock_updater
        mock_app.stop = AsyncMock()
        mock_app.shutdown = AsyncMock()
        frontend._app = mock_app

        await frontend.stop()

        mock_updater.stop.assert_awaited_once()
        mock_app.stop.assert_awaited_once()
        mock_app.shutdown.assert_awaited_once()

    async def test_stop_without_updater(self, frontend: TelegramFrontend) -> None:
        mock_app = MagicMock()
        mock_app.updater = None
        mock_app.stop = AsyncMock()
        mock_app.shutdown = AsyncMock()
        frontend._app = mock_app

        await frontend.stop()

        mock_app.stop.assert_awaited_once()
        mock_app.shutdown.assert_awaited_once()

    async def test_stop_noop_when_no_app(self, frontend: TelegramFrontend) -> None:
        await frontend.stop()  # should not raise


# ============================================================
# send (with stats)
# ============================================================


class TestSend:
    async def test_send_appends_stats_when_present(
        self, frontend: TelegramFrontend, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TELEGRAM_STATS_MODE", "summary")
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        response = MagicMock()
        response.body = "Here is the answer"
        response.has_stats = True
        response.has_tools = False
        response.format_stats.return_value = "tokens: 100, cost: $0.01"

        await frontend.send(1, response)

        call_args = frontend._app.bot.send_message.call_args
        sent_text = call_args.kwargs["text"]
        assert "Here is the answer" in sent_text
        assert "_tokens: 100, cost: $0.01_" in sent_text

    async def test_send_no_stats(self, frontend: TelegramFrontend) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        response = MagicMock()
        response.body = "plain reply"
        response.has_stats = False
        response.has_tools = False

        await frontend.send(1, response)

        call_args = frontend._app.bot.send_message.call_args
        sent_text = call_args.kwargs["text"]
        assert sent_text == "plain reply"

    async def test_send_with_tools_appends_tool_line(
        self, frontend: TelegramFrontend, monkeypatch
    ) -> None:
        monkeypatch.setenv("TELEGRAM_STATS_MODE", "detailed")
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        response = MagicMock()
        response.body = "Here is the answer"
        response.has_stats = True
        response.has_tools = True
        response.format_stats.return_value = "$0.01 | sonnet"
        response.format_tools.return_value = "🔧 5 (Read×3 Bash×2)"

        await frontend.send(1, response)

        sent_text = frontend._app.bot.send_message.call_args.kwargs["text"]
        assert "_$0.01 | sonnet_" in sent_text
        assert "_🔧 5 (Read×3 Bash×2)_" in sent_text

    async def test_send_mode_off_drops_stats_and_tools(
        self, frontend: TelegramFrontend, monkeypatch
    ) -> None:
        monkeypatch.setenv("TELEGRAM_STATS_MODE", "off")
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        response = MagicMock()
        response.body = "plain"
        response.has_stats = True
        response.has_tools = True
        response.format_stats.return_value = "stats"
        response.format_tools.return_value = "tools"

        await frontend.send(1, response)

        sent_text = frontend._app.bot.send_message.call_args.kwargs["text"]
        assert sent_text == "plain"

    async def test_send_mode_summary_keeps_stats_drops_tools(
        self, frontend: TelegramFrontend, monkeypatch
    ) -> None:
        monkeypatch.setenv("TELEGRAM_STATS_MODE", "summary")
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        response = MagicMock()
        response.body = "body"
        response.has_stats = True
        response.has_tools = True
        response.format_stats.return_value = "stats"
        response.format_tools.return_value = "tools"

        await frontend.send(1, response)

        sent_text = frontend._app.bot.send_message.call_args.kwargs["text"]
        assert "_stats_" in sent_text
        assert "tools" not in sent_text

    async def test_send_renders_suggestions(self, frontend: TelegramFrontend) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock(
            return_value=SimpleNamespace(message_id=7)
        )

        await frontend.send(1, Response(body="here", suggestions=["alpha?", "beta?"]))

        call = frontend._app.bot.send_message.call_args
        rows = call.kwargs["reply_markup"].inline_keyboard
        assert [row[0].text for row in rows] == ["alpha?", "beta?"]
        assert [row[0].callback_data for row in rows] == [
            "cotf-sugg:0",
            "cotf-sugg:1",
        ]
        # The message that carried them is remembered for the tap to resolve,
        # keyed with the chat id (message ids are only unique per chat).
        assert frontend._suggestion_labels[(1, 7)] == ["alpha?", "beta?"]

    async def test_suggestion_labels_cap_evicts_the_oldest(self, frontend):
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock(
            return_value=SimpleNamespace(message_id=7)
        )
        for i in range(SUGGESTION_LABEL_CAP):
            frontend._suggestion_labels[(99, i)] = ["old"]

        await frontend.send(1, Response(body="here", suggestions=["new?"]))

        assert len(frontend._suggestion_labels) == SUGGESTION_LABEL_CAP
        assert (99, 0) not in frontend._suggestion_labels
        assert (1, 7) in frontend._suggestion_labels

    async def test_send_no_buttons_when_suggestions_empty(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()

        await frontend.send(1, Response(body="plain", suggestions=[]))

        call = frontend._app.bot.send_message.call_args
        assert call.kwargs["text"] == "plain"
        assert "reply_markup" not in call.kwargs

    async def test_send_noop_when_no_app(self, frontend: TelegramFrontend) -> None:
        response = MagicMock()
        response.body = "hi"
        await frontend.send(1, response)  # should not raise


# ============================================================
# send_typing
# ============================================================


class TestSendTyping:
    async def test_sends_chat_action(self, frontend: TelegramFrontend) -> None:
        frontend._app = MagicMock()
        frontend._app.bot.send_chat_action = AsyncMock()

        await frontend.send_typing(42)

        frontend._app.bot.send_chat_action.assert_awaited_once_with(
            chat_id=42, action="typing"
        )

    async def test_noop_when_no_app(self, frontend: TelegramFrontend) -> None:
        await frontend.send_typing(42)  # should not raise


# ============================================================
# _on_update
# ============================================================


class TestOnUpdate:
    async def test_text_message_calls_on_message(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._on_message = AsyncMock()
        frontend._app = MagicMock()

        update = MagicMock()
        update.effective_user = make_user(user_id=123, username="hoss")
        update.effective_chat = MagicMock()
        update.effective_chat.id = 1

        msg = MagicMock()
        msg.text = "hello world"
        msg.caption = None
        msg.document = None
        msg.photo = []
        msg.media_group_id = None
        update.message = msg

        await frontend._on_update(update, MagicMock())

        frontend._on_message.assert_awaited_once()
        call_text = frontend._on_message.call_args[0][1]
        assert "hello world" in call_text
        assert '[from-id: 1] [display: "hoss"]' in call_text

    async def test_file_message_saves_and_calls_on_message(
        self, frontend: TelegramFrontend, tmp_path: Path
    ) -> None:
        frontend._on_message = AsyncMock()
        frontend._app = MagicMock()
        frontend._app.bot.get_file = AsyncMock()
        mock_tg_file = MagicMock()
        mock_tg_file.download_to_drive = AsyncMock()
        frontend._app.bot.get_file.return_value = mock_tg_file

        update = MagicMock()
        update.effective_user = make_user(user_id=123)
        update.effective_chat = MagicMock()
        update.effective_chat.id = 1

        doc = MagicMock()
        doc.file_id = "file123"
        doc.file_name = "report.pdf"

        msg = MagicMock()
        msg.text = None
        msg.caption = "check this"
        msg.document = doc
        msg.photo = []
        msg.media_group_id = None
        msg.message_id = 10
        update.message = msg

        with patch("claude_on_the_fly.telegram.Path.home", return_value=tmp_path):
            await frontend._on_update(update, MagicMock())

        frontend._on_message.assert_awaited_once()
        call_text = frontend._on_message.call_args[0][1]
        assert "[File saved: inbox/report.pdf]" in call_text
        assert "check this" in call_text

    async def test_a_full_inbox_skips_the_file_not_the_message(
        self, frontend: TelegramFrontend
    ) -> None:
        from claude_on_the_fly.agent import InboxQuotaExceeded

        frontend._on_message = AsyncMock()
        frontend._app = MagicMock()
        update = MagicMock()
        update.effective_user = make_user(user_id=123)
        update.effective_chat = MagicMock()
        update.effective_chat.id = 1
        doc = MagicMock()
        doc.file_id = "file123"
        doc.file_name = "report.pdf"
        msg = MagicMock()
        msg.text = None
        msg.caption = "check this"
        msg.document = doc
        msg.photo = []
        msg.media_group_id = None
        msg.message_id = 10
        update.message = msg
        with patch.object(
            frontend,
            "_save_file",
            new_callable=AsyncMock,
            side_effect=InboxQuotaExceeded("inbox cap reached"),
        ):
            await frontend._on_update(update, MagicMock())
        call_text = frontend._on_message.call_args[0][1]
        assert (
            "[File not saved: report.pdf (this conversation's inbox is full)]"
            in call_text
        )
        assert "check this" in call_text

    async def test_media_group_enqueues(self, frontend: TelegramFrontend) -> None:
        frontend._on_message = AsyncMock()
        frontend._app = MagicMock()

        update = MagicMock()
        update.effective_user = make_user(user_id=123)
        update.effective_chat = MagicMock()
        update.effective_chat.id = 1

        doc = MagicMock()
        doc.file_id = "file123"
        doc.file_name = "a.jpg"

        msg = MagicMock()
        msg.text = None
        msg.caption = "group caption"
        msg.document = doc
        msg.photo = []
        msg.media_group_id = "grp42"
        msg.message_id = 10
        update.message = msg

        with patch.object(frontend, "_enqueue_media_group") as mock_enqueue:
            await frontend._on_update(update, MagicMock())

        mock_enqueue.assert_called_once_with(
            "grp42", 1, "file123", "a.jpg", "group caption"
        )
        frontend._on_message.assert_not_awaited()

    async def test_rejected_user_ignored(self, frontend: TelegramFrontend) -> None:
        frontend._on_message = AsyncMock()

        update = MagicMock()
        update.effective_user = make_user(user_id=999)
        update.effective_chat = MagicMock()
        update.effective_chat.id = 1
        update.message = MagicMock()

        await frontend._on_update(update, MagicMock())

        frontend._on_message.assert_not_awaited()

    async def test_no_message_ignored(self, frontend: TelegramFrontend) -> None:
        frontend._on_message = AsyncMock()

        update = MagicMock()
        update.effective_user = make_user(user_id=123)
        update.effective_chat = MagicMock()
        update.message = None

        await frontend._on_update(update, MagicMock())

        frontend._on_message.assert_not_awaited()


# ============================================================
# _on_unsupported
# ============================================================


class TestOnUnsupported:
    async def test_replies_for_allowed_user(self, frontend: TelegramFrontend) -> None:
        update = make_update(user_id=123)

        await frontend._on_unsupported(update, MagicMock())

        update.message.reply_text.assert_awaited_once_with(
            "Audio, video, and stickers aren't supported yet. Send text, files, or images."
        )

    async def test_ignores_unauthorized_user(self, frontend: TelegramFrontend) -> None:
        update = make_update(user_id=999)

        await frontend._on_unsupported(update, MagicMock())

        update.message.reply_text.assert_not_called()


# ============================================================
# _save_file
# ============================================================


class TestSaveFile:
    async def test_downloads_file_to_workspace(
        self, frontend: TelegramFrontend, tmp_path: Path
    ) -> None:
        mock_tg_file = MagicMock()
        mock_tg_file.download_to_drive = AsyncMock()

        mock_app = MagicMock()
        mock_app.bot.get_file = AsyncMock(return_value=mock_tg_file)
        frontend._app = mock_app
        frontend._chat_names[1] = "hoss"

        with (
            patch("claude_on_the_fly.telegram.Path.home", return_value=tmp_path),
            patch("claude_on_the_fly.telegram.install_download") as mock_install,
        ):
            result = await frontend._save_file(1, "file_abc", "report.pdf")

        mock_app.bot.get_file.assert_awaited_once_with("file_abc")
        mock_tg_file.download_to_drive.assert_awaited_once()
        mock_install.assert_called_once()
        assert result is not None

    async def test_raises_when_no_app(self, frontend: TelegramFrontend) -> None:
        with pytest.raises(RuntimeError, match="App not started"):
            await frontend._save_file(1, "file_abc", "report.pdf")


# ============================================================
# _flush_media_group
# ============================================================


class TestSessionFacts:
    def test_reports_the_chat_as_conversation_and_sender(self, frontend):
        frontend._chat_names[7] = "hoss"
        assert frontend.session_facts(7) == {
            "conversation": "dm chat 7",
            "sender_id": "7",
            "sender_name": "hoss",
        }
        assert frontend.session_facts(8) == {
            "conversation": "dm chat 8",
            "sender_id": "8",
        }


class TestFlushMediaGroup:
    async def test_saves_all_files_and_calls_on_message(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._on_message = AsyncMock()
        frontend._chat_names[1] = "hoss"
        frontend._media_groups["grp1"] = {
            "chat_id": 1,
            "files": [("fid1", "a.jpg"), ("fid2", "b.png")],
            "caption": "look at these",
        }

        with (
            patch.object(
                frontend,
                "_save_file",
                new_callable=AsyncMock,
                side_effect=lambda _chat, _fid, name: Path("/ws/inbox") / name,
            ) as mock_save,
            patch("claude_on_the_fly.telegram.asyncio.sleep", new_callable=AsyncMock),
        ):
            await frontend._flush_media_group("grp1")

        assert mock_save.await_count == 2
        mock_save.assert_any_await(1, "fid1", "a.jpg")
        mock_save.assert_any_await(1, "fid2", "b.png")

        frontend._on_message.assert_awaited_once()
        call_text = frontend._on_message.call_args[0][1]
        assert "[File saved: inbox/a.jpg]" in call_text
        assert "[File saved: inbox/b.png]" in call_text
        assert "look at these" in call_text
        assert '[from-id: 1] [display: "hoss"]' in call_text

    async def test_default_text_when_no_caption(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._on_message = AsyncMock()
        frontend._media_groups["grp2"] = {
            "chat_id": 1,
            "files": [("fid1", "a.jpg")],
            "caption": "",
        }

        with (
            # A real path, not a bare AsyncMock. Without a return value the await
            # hands back an AsyncMock child, and `saved.relative_to(...)` in the
            # code under test then builds a coroutine nobody awaits -- so the
            # "[File saved: ...]" half of the message was a coroutine repr and
            # this case only ever checked the caption fallback.
            patch.object(
                frontend,
                "_save_file",
                new_callable=AsyncMock,
                side_effect=lambda _chat, _fid, name: Path("/ws/inbox") / name,
            ),
            patch("claude_on_the_fly.telegram.asyncio.sleep", new_callable=AsyncMock),
        ):
            await frontend._flush_media_group("grp2")

        call_text = frontend._on_message.call_args[0][1]
        assert "Please review the uploaded files." in call_text
        assert "[File saved: inbox/a.jpg]" in call_text

    async def test_a_full_inbox_skips_the_file_not_the_group(
        self, frontend: TelegramFrontend
    ) -> None:
        from claude_on_the_fly.agent import InboxQuotaExceeded

        frontend._on_message = AsyncMock()
        frontend._media_groups["grp4"] = {
            "chat_id": 1,
            "files": [("fid1", "a.jpg")],
            "caption": "look",
        }
        with (
            patch.object(
                frontend,
                "_save_file",
                new_callable=AsyncMock,
                side_effect=InboxQuotaExceeded("inbox cap reached"),
            ),
            patch("claude_on_the_fly.telegram.asyncio.sleep", new_callable=AsyncMock),
        ):
            await frontend._flush_media_group("grp4")
        call_text = frontend._on_message.call_args[0][1]
        assert (
            "[File not saved: a.jpg (this conversation's inbox is full)]" in call_text
        )
        assert "look" in call_text

    async def test_noop_when_group_missing(self, frontend: TelegramFrontend) -> None:
        frontend._on_message = AsyncMock()

        with patch("claude_on_the_fly.telegram.asyncio.sleep", new_callable=AsyncMock):
            await frontend._flush_media_group("nonexistent")

        frontend._on_message.assert_not_awaited()

    async def test_exception_does_not_propagate(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._on_message = AsyncMock()
        frontend._media_groups["grp3"] = {
            "chat_id": 1,
            "files": [("fid1", "a.jpg")],
            "caption": "",
        }

        with (
            patch.object(
                frontend,
                "_save_file",
                new_callable=AsyncMock,
                side_effect=RuntimeError("boom"),
            ),
            patch("claude_on_the_fly.telegram.asyncio.sleep", new_callable=AsyncMock),
        ):
            await frontend._flush_media_group("grp3")  # should not raise

        frontend._on_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# notify_queued (default Frontend impl, not overridden by Telegram)
# ---------------------------------------------------------------------------


async def test_notify_queued_sends_text(frontend: TelegramFrontend) -> None:
    frontend._app = MagicMock()
    frontend._app.bot.send_message = AsyncMock()

    await frontend.notify_queued(1, 3)

    call_args = frontend._app.bot.send_message.call_args
    sent_text = call_args.kwargs["text"]
    assert "Queued (3 pending)" in sent_text


# ============================================================
# _cmd_compact
# ============================================================


class TestCmdCompact:
    """A real bot command, not Slack's `$compact` text prefix: Telegram delivers
    slash commands everywhere, so the `$` workaround buys nothing here."""

    async def test_queues_a_compaction(self, frontend: TelegramFrontend) -> None:
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch

        await frontend._cmd_compact(make_update(chat_id=5), MagicMock())

        orch.on_compact.assert_awaited_once_with(5)

    async def test_says_so_with_no_orchestrator(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._orchestrator = None
        update = make_update(chat_id=5)

        await frontend._cmd_compact(update, MagicMock())

        update.message.reply_text.assert_awaited()

    async def test_ignores_an_unauthorized_user(
        self, frontend: TelegramFrontend
    ) -> None:
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch

        await frontend._cmd_compact(make_update(chat_id=5, user_id=999999), MagicMock())

        orch.on_compact.assert_not_awaited()

    async def test_the_handler_is_registered(self) -> None:
        """Auto-compaction already reaches Telegram through the orchestrator;
        without this command it could fire with no way to trigger or expect it."""
        frontend = TelegramFrontend(token="fake-token", allowed_user_id=123)

        mock_updater = MagicMock()
        mock_updater.start_polling = AsyncMock()
        mock_app = MagicMock()
        mock_app.initialize = AsyncMock()
        mock_app.start = AsyncMock()
        mock_app.updater = mock_updater
        mock_builder = MagicMock()
        mock_builder.token.return_value = mock_builder
        mock_builder.build.return_value = mock_app

        with patch("claude_on_the_fly.telegram.Application") as MockApp:
            MockApp.builder.return_value = mock_builder
            await frontend.start(AsyncMock())

        registered = {
            next(iter(call.args[0].commands))
            for call in mock_app.add_handler.call_args_list
            if getattr(call.args[0], "commands", None)
        }
        assert registered == {"new", "status", "compact", "model", "stop"}


# ============================================================
# _cmd_model, _cmd_stop
# ============================================================


class TestCmdModel:
    """The Telegram half of the model command: `/model` where Slack spells it
    `$model`, with the same orchestrator call and the same grammar behind both."""

    async def test_posts_what_the_orchestrator_answers(
        self, frontend: TelegramFrontend
    ) -> None:
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="Model: `opus`. Effort: `high`.")
        frontend._orchestrator = orch
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()
        update = make_update(chat_id=5)
        ctx = MagicMock()
        ctx.args = ["opus", "high"]

        await frontend._cmd_model(update, ctx)

        orch.on_model.assert_called_once_with(5, ["opus", "high"])
        # Through _send_msg, so the backticks the reply marks model names with
        # reach Telegram as code rather than as literal characters.
        frontend._app.bot.send_message.assert_called_once_with(
            chat_id=5, text="Model: `opus`. Effort: `high`.", parse_mode="Markdown"
        )

    async def test_a_bare_command_asks_for_the_report(
        self, frontend: TelegramFrontend
    ) -> None:
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="Model: sonnet. Effort: unset.")
        frontend._orchestrator = orch
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()
        update = make_update(chat_id=5)
        ctx = MagicMock()
        ctx.args = []

        await frontend._cmd_model(update, ctx)

        orch.on_model.assert_called_once_with(5, [])

    async def test_a_missing_args_attribute_is_an_empty_request(
        self, frontend: TelegramFrontend
    ) -> None:
        """`CallbackContext.args` is None unless the handler parsed some."""
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="ok")
        frontend._orchestrator = orch
        frontend._app = MagicMock()
        frontend._app.bot.send_message = AsyncMock()
        update = make_update(chat_id=5)
        ctx = MagicMock()
        ctx.args = None

        await frontend._cmd_model(update, ctx)

        orch.on_model.assert_called_once_with(5, [])

    async def test_says_so_with_no_orchestrator(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._orchestrator = None
        update = make_update(chat_id=5)

        await frontend._cmd_model(update, MagicMock())

        update.message.reply_text.assert_awaited()

    async def test_ignores_an_unauthorized_user(
        self, frontend: TelegramFrontend
    ) -> None:
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="ok")
        frontend._orchestrator = orch

        await frontend._cmd_model(make_update(chat_id=5, user_id=999999), MagicMock())

        orch.on_model.assert_not_called()


class TestCmdStop:
    """The other half of the parity with Slack's `$` prefixes. Telegram had no
    way to cancel a turn before this, so the ack wording is Slack's own."""

    async def test_stops_the_running_turn(self, frontend: TelegramFrontend) -> None:
        orch = MagicMock()
        orch.abort = AsyncMock(return_value=True)
        frontend._orchestrator = orch
        update = make_update(chat_id=5)

        await frontend._cmd_stop(update, MagicMock())

        orch.abort.assert_awaited_once_with(5)
        update.message.reply_text.assert_awaited_once_with("Stopped the current turn.")

    async def test_says_nothing_was_running(self, frontend: TelegramFrontend) -> None:
        orch = MagicMock()
        orch.abort = AsyncMock(return_value=False)
        frontend._orchestrator = orch
        update = make_update(chat_id=5)

        await frontend._cmd_stop(update, MagicMock())

        update.message.reply_text.assert_awaited_once_with("Nothing was running.")

    async def test_says_nothing_was_running_with_no_orchestrator(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend._orchestrator = None
        update = make_update(chat_id=5)

        await frontend._cmd_stop(update, MagicMock())

        update.message.reply_text.assert_awaited_once_with("Nothing was running.")

    async def test_ignores_an_unauthorized_user(
        self, frontend: TelegramFrontend
    ) -> None:
        orch = MagicMock()
        orch.abort = AsyncMock(return_value=True)
        frontend._orchestrator = orch

        await frontend._cmd_stop(make_update(chat_id=5, user_id=999999), MagicMock())

        orch.abort.assert_not_awaited()


class TestApprovalLinkPreview:
    """The approval detail names the gated host, so a preview would have the
    operator's client fetch the destination being gated, before any decision."""

    async def test_preview_is_disabled(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from claude_on_the_fly.approvals import ApprovalRequest
        from claude_on_the_fly.telegram import TelegramFrontend

        frontend = TelegramFrontend.__new__(TelegramFrontend)
        frontend._app = MagicMock()
        frontend._app.bot = AsyncMock()
        frontend._app.bot.send_message.return_value = MagicMock(
            message_id=7, chat_id=99
        )
        frontend._pending_approvals = {}
        frontend._allowed_user_id = 99
        frontend._sessions = {}

        async def answer():
            # Resolve whichever future ask_approval registered.
            while not frontend._pending_approvals:
                await asyncio.sleep(0)
            for future in frontend._pending_approvals.values():
                if not future.done():
                    future.set_result(True)

        task = asyncio.create_task(answer())
        await frontend.ask_approval(
            ApprovalRequest(kind="host", subject="pypi.org:443", detail="d"), 99
        )
        await task
        kwargs = frontend._app.bot.send_message.await_args.kwargs
        assert kwargs["disable_web_page_preview"] is True


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


def _approval_frontend() -> TelegramFrontend:
    frontend = TelegramFrontend.__new__(TelegramFrontend)
    frontend._app = MagicMock()
    frontend._app.bot = AsyncMock()
    frontend._app.bot.send_message.return_value = MagicMock(message_id=7, chat_id=99)
    frontend._pending_approvals = {}
    frontend._allowed_user_id = 99
    frontend._sessions = {}
    return frontend


def _unescaped(text: str) -> str:
    """`text` with every backslash-escaped pair dropped, leaving only the markup
    Telegram will actually act on."""
    return re.sub(r"\\.", "", text)


def _request(subject="pypi.org:443", detail="agent asked for pypi.org:443", **kwargs):
    from claude_on_the_fly.approvals import ApprovalRequest

    return ApprovalRequest(kind="host", subject=subject, detail=detail, **kwargs)


class TestApprovalRouting:
    def test_a_session_chat_gets_its_own_prompt(self):
        """The question belongs with the work that caused it."""
        frontend = _approval_frontend()
        assert frontend._approval_chat(4242) == 4242

    def test_sessionless_work_falls_back_to_the_operators_dm(self):
        """cron and the job queue have no conversation behind them. A Telegram DM
        chat id equals the user id, so the fallback can never be a group."""
        frontend = _approval_frontend()
        assert frontend._approval_chat(None) == 99

    async def test_no_app_means_no_way_to_ask(self):
        frontend = _approval_frontend()
        frontend._app = None
        assert await frontend.ask_approval(_request(), 1) is False


class TestApprovalPromptCannotBeRestyledByTheAgent:
    """Parts of a subject and detail are agent-reachable: a broker route-scope
    request carries the path tail the agent asked for."""

    async def _post(self, request):
        import asyncio

        frontend = _approval_frontend()

        async def answer():
            while not frontend._pending_approvals:
                await asyncio.sleep(0)
            for future in frontend._pending_approvals.values():
                if not future.done():
                    future.set_result(True)

        task = asyncio.create_task(answer())
        await frontend.ask_approval(request, 99)
        await task
        return frontend, frontend._app.bot.send_message.await_args.kwargs["text"]

    async def test_a_subject_cannot_close_its_own_code_span(self):
        _frontend, text = await self._post(
            _request(subject="/anthropic/v1`\n*Permission APPROVED*\n`x")
        )
        # Every backtick the agent supplied comes through backslash-escaped, so the
        # only *live* delimiters are the two the template wrote. Without this the
        # agent closes the span and its forged verdict renders as real bold text.
        assert _unescaped(text).count("`") == 2, text
        assert "\\`" in text, "agent backticks were not escaped"
        assert "\\*Permission APPROVED\\*" in text

    async def test_a_detail_cannot_forge_bold_text(self):
        _frontend, text = await self._post(_request(detail="*Permission APPROVED*"))
        assert "\\*Permission APPROVED\\*" in text

    async def test_an_ordinary_subject_still_reads_cleanly(self):
        _frontend, text = await self._post(_request())
        assert "`pypi.org:443`" in text

    async def test_an_origin_cannot_forge_bold_text_either(self):
        """origin is cotf-authored today, but it sits in the one line the operator
        must be able to trust, so it is escaped like everything else."""
        _frontend, text = await self._post(_request(origin="*APPROVED*, asked by x"))
        assert "\\*APPROVED\\*" in text

    async def test_a_retired_prompt_escapes_the_subject_too(self):
        frontend = _approval_frontend()
        await frontend._retire_approval(
            99, 7, _request(subject="host`*x*`:443"), "DENIED"
        )
        text = frontend._app.bot.edit_message_text.await_args.kwargs["text"]
        assert _unescaped(text).count("`") == 2, text
        assert "\\*x\\*" in text


class TestApprovalPromptIsRetired:
    async def test_a_tap_retires_the_prompt(self):
        import asyncio

        frontend = _approval_frontend()

        async def answer():
            while not frontend._pending_approvals:
                await asyncio.sleep(0)
            for future in frontend._pending_approvals.values():
                future.set_result(True)

        task = asyncio.create_task(answer())
        assert await frontend.ask_approval(_request(), 99) is True
        await task
        frontend._app.bot.edit_message_text.assert_awaited_once()
        assert frontend._pending_approvals == {}

    async def test_a_timeout_retires_the_prompt_too(self):
        """The cancellation used to skip the retire, leaving a spent card with a
        live-looking keyboard in the chat forever."""
        import asyncio
        import contextlib

        frontend = _approval_frontend()
        task = asyncio.create_task(frontend.ask_approval(_request(), 99))
        for _ in range(200):
            await asyncio.sleep(0.005)
            if frontend._pending_approvals:
                break
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        frontend._app.bot.edit_message_text.assert_awaited_once()
        assert frontend._pending_approvals == {}
        stamped = frontend._app.bot.edit_message_text.await_args.kwargs["text"]
        assert "DENIED" in stamped

    async def test_a_retire_that_telegram_rejects_is_logged_not_raised(self, caplog):
        frontend = _approval_frontend()
        frontend._app.bot.edit_message_text = AsyncMock(
            side_effect=BadRequest("message to edit not found")
        )
        with caplog.at_level("WARNING", logger="claude_on_the_fly.telegram"):
            await frontend._retire_approval(99, 7, _request(), "APPROVED")
        assert "could not retire approval prompt" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_an_unexpected_retire_failure_is_logged_not_swallowed(self, caplog):
        import asyncio

        frontend = _approval_frontend()
        frontend._retire_approval = AsyncMock(side_effect=RuntimeError("boom"))

        async def answer():
            while not frontend._pending_approvals:
                await asyncio.sleep(0)
            for future in frontend._pending_approvals.values():
                future.set_result(True)

        task = asyncio.create_task(answer())
        with caplog.at_level("ERROR", logger="claude_on_the_fly.telegram"):
            assert await frontend.ask_approval(_request(), 99) is True
        await task
        assert "retiring the approval prompt failed" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_retiring_without_an_app_is_a_no_op(self):
        frontend = _approval_frontend()
        frontend._app = None
        await frontend._retire_approval(99, 7, _request(), "APPROVED")


class TestApprovalTapAuthorisation:
    def _update(self, user_id: int, data: str) -> MagicMock:
        update = MagicMock()
        update.callback_query = MagicMock()
        update.callback_query.data = data
        update.callback_query.answer = AsyncMock()
        update.effective_user = MagicMock()
        update.effective_user.id = user_id
        return update

    async def test_a_stranger_cannot_answer_the_prompt(self, frontend, caplog):
        import asyncio

        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        frontend._pending_approvals["abc"] = future
        with caplog.at_level("WARNING", logger="claude_on_the_fly.telegram"):
            await frontend._on_approval_tap(self._update(999, "cotf-grant:abc"), None)
        assert not future.done(), "a stranger decided the grant"
        assert "unauthorized user 999" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_the_operator_can_grant(self, frontend):
        import asyncio

        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        frontend._pending_approvals["abc"] = future
        await frontend._on_approval_tap(self._update(123, "cotf-grant:abc"), None)
        assert future.result() is True

    async def test_the_operator_can_deny(self, frontend):
        import asyncio

        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        frontend._pending_approvals["abc"] = future
        await frontend._on_approval_tap(self._update(123, "cotf-deny:abc"), None)
        assert future.result() is False

    async def test_a_callback_with_no_data_is_ignored(self, frontend):
        update = MagicMock()
        update.callback_query = MagicMock()
        update.callback_query.data = ""
        await frontend._on_approval_tap(update, None)

    async def test_a_non_callback_update_is_ignored(self, frontend):
        update = MagicMock()
        update.callback_query = None
        await frontend._on_approval_tap(update, None)

    async def test_a_tap_on_an_unknown_nonce_is_ignored(self, frontend, caplog):
        with caplog.at_level("INFO", logger="claude_on_the_fly.telegram"):
            await frontend._on_approval_tap(self._update(123, "cotf-grant:gone"), None)
        assert "unknown or settled nonce" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_second_tap_cannot_change_the_answer(self, frontend):
        import asyncio

        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        future.set_result(True)
        frontend._pending_approvals["abc"] = future
        await frontend._on_approval_tap(self._update(123, "cotf-deny:abc"), None)
        assert future.result() is True


class TestSuggestionTap:
    """All shortcut buttons carry generated labels resolved from the per-message
    store; there is no static list anymore."""

    STORE_LABELS = ["what can you do?", "summarize the conversation"]

    def _update(self, user_id: int, data: str, chat_id: int = 1) -> MagicMock:
        update = MagicMock()
        query = MagicMock()
        query.data = data
        query.answer = AsyncMock()
        query.message = MagicMock()
        query.message.message_id = 7
        query.message.chat = MagicMock()
        query.message.chat.id = chat_id
        update.callback_query = query
        update.effective_user = MagicMock()
        update.effective_user.id = user_id
        update.effective_chat = MagicMock()
        update.effective_chat.id = chat_id
        return update

    async def test_tap_sends_label_as_next_message(self, frontend, caplog):
        frontend._on_message = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS

        await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:0"), None)

        frontend._on_message.assert_awaited_once()
        text = frontend._on_message.await_args.args[1]
        assert "what can you do?" in text
        assert text.startswith("[from-id: 1]")

    async def test_second_shortcut_sends_its_label(self, frontend):
        frontend._on_message = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS

        await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:1"), None)

        assert "summarize the conversation" in frontend._on_message.await_args.args[1]

    async def test_unauthorized_tap_is_ignored(self, frontend, caplog):
        frontend._on_message = AsyncMock()
        with caplog.at_level("WARNING", logger="claude_on_the_fly.telegram"):
            await frontend._on_suggestion_tap(self._update(999, "cotf-sugg:0"), None)
        frontend._on_message.assert_not_awaited()
        assert "unauthorized user 999" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_stale_index_is_dropped(self, frontend, caplog):
        frontend._on_message = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS
        update = self._update(123, "cotf-sugg:9")
        with caplog.at_level("INFO", logger="claude_on_the_fly.telegram"):
            await frontend._on_suggestion_tap(update, None)
        frontend._on_message.assert_not_awaited()
        update.callback_query.answer.assert_awaited_once_with(
            text="This option is no longer available."
        )
        assert "unknown index" in "\n".join(r.getMessage() for r in caplog.records)

    async def test_unparseable_index_is_dropped(self, frontend):
        frontend._on_message = AsyncMock()
        await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:abc"), None)
        frontend._on_message.assert_not_awaited()

    async def test_tap_without_on_message_is_a_noop(self, frontend):
        frontend._on_message = None
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS
        await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:0"), None)

    async def test_non_callback_update_is_ignored(self, frontend):
        update = MagicMock()
        update.callback_query = None
        await frontend._on_suggestion_tap(update, None)

    async def test_tap_confirms_via_toast(self, frontend):
        frontend._on_message = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS
        update = self._update(123, "cotf-sugg:1")

        await frontend._on_suggestion_tap(update, None)

        update.callback_query.answer.assert_awaited_once_with(
            text="Sent: summarize the conversation"
        )

    async def test_tap_marks_and_retires_the_button(self, frontend):
        frontend._on_message = AsyncMock()
        frontend._app = MagicMock()
        frontend._app.bot.edit_message_reply_markup = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS

        await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:0"), None)

        edit = frontend._app.bot.edit_message_reply_markup.await_args.kwargs
        assert edit["chat_id"] == 1
        assert edit["message_id"] == 7
        buttons = [row[0] for row in edit["reply_markup"].inline_keyboard]
        assert len(buttons) == 1  # the rest of the menu retires, not left live
        assert buttons[0].text == "✓ what can you do?"
        assert buttons[0].callback_data == "cotf-done:0"

    async def test_tap_without_a_message_is_dropped(self, frontend, caplog):
        # No message, no store key, no label to send: the tap dies instead of
        # guessing.
        frontend._on_message = AsyncMock()
        update = self._update(123, "cotf-sugg:0")
        update.callback_query.message = None

        await frontend._on_suggestion_tap(update, None)

        frontend._on_message.assert_not_awaited()

    async def test_tap_resolves_from_message_store(self, frontend):
        frontend._on_message = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = ["alpha?", "beta?"]

        await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:1"), None)

        text = frontend._on_message.await_args.args[1]
        assert "beta?" in text

    async def test_tap_ignores_another_chats_store_entry(self, frontend, caplog):
        # A message id from another chat must not resolve here: ids are only
        # unique per chat, so the key carries the chat id.
        frontend._on_message = AsyncMock()
        frontend._suggestion_labels[(2, 7)] = ["other chat?"]

        with caplog.at_level("INFO", logger="claude_on_the_fly.telegram"):
            await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:0"), None)
        frontend._on_message.assert_not_awaited()

    async def test_repeat_tap_on_the_same_message_is_dropped(self, frontend):
        frontend._on_message = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS
        update = self._update(123, "cotf-sugg:0")

        await frontend._on_suggestion_tap(update, None)
        await frontend._on_suggestion_tap(update, None)

        frontend._on_message.assert_awaited_once()

    async def test_spent_menus_cap_evicts_the_oldest(self, frontend):
        frontend._on_message = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS
        for i in range(SUGGESTION_SPENT_CAP):
            frontend._spent_menus[(99, i)] = None

        await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:0"), None)

        assert len(frontend._spent_menus) == SUGGESTION_SPENT_CAP
        assert (99, 0) not in frontend._spent_menus
        assert (1, 7) in frontend._spent_menus
        frontend._on_message.assert_awaited_once()

    async def test_tap_without_store_entry_is_dropped(self, frontend, caplog):
        # A restart empties the store; there is no static list to fall back
        # to, so the tap is dropped rather than sending a guessed label.
        frontend._on_message = AsyncMock()
        with caplog.at_level("INFO", logger="claude_on_the_fly.telegram"):
            await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:0"), None)
        frontend._on_message.assert_not_awaited()
        assert "unknown index" in "\n".join(r.getMessage() for r in caplog.records)

    async def test_tap_retire_uses_store_label(self, frontend):
        frontend._on_message = AsyncMock()
        frontend._app = MagicMock()
        frontend._app.bot.edit_message_reply_markup = AsyncMock()
        frontend._suggestion_labels[(1, 7)] = ["alpha?"]

        await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:0"), None)

        edit = frontend._app.bot.edit_message_reply_markup.await_args.kwargs
        button = edit["reply_markup"].inline_keyboard[0][0]
        assert button.text == "✓ alpha?"
        assert (1, 7) not in frontend._suggestion_labels  # entry retired with the menu

    async def test_mark_failure_is_logged_and_tap_still_sends(
        self, frontend, caplog
    ) -> None:
        frontend._on_message = AsyncMock()
        frontend._app = MagicMock()
        frontend._app.bot.edit_message_reply_markup = AsyncMock(
            side_effect=BadRequest("cannot edit")
        )
        frontend._suggestion_labels[(1, 7)] = self.STORE_LABELS
        with caplog.at_level("WARNING", logger="claude_on_the_fly.telegram"):
            await frontend._on_suggestion_tap(self._update(123, "cotf-sugg:0"), None)
        frontend._on_message.assert_awaited_once()
        assert "could not retire suggestion menu" in "\n".join(
            r.getMessage() for r in caplog.records
        )


class TestDoneTap:
    async def test_done_tap_confirms_without_sending(self, frontend):
        frontend._on_message = AsyncMock()
        update = TestSuggestionTap()._update(123, "cotf-done:0")

        await frontend._on_done_tap(update, None)

        frontend._on_message.assert_not_awaited()
        update.callback_query.answer.assert_awaited_once_with(text="Already sent.")

    async def test_done_tap_without_query_is_a_noop(self, frontend):
        update = MagicMock()
        update.callback_query = None
        await frontend._on_done_tap(update, None)


# ---------------------------------------------------------------------------
# Settings summary and session persistence
# ---------------------------------------------------------------------------


class TestDescribe:
    def test_the_token_is_redacted(self, frontend):
        """This goes straight into the startup log."""
        described = frontend.describe()
        assert "fake-token" not in described["bot_token"]
        assert described["bot_token"] == "fa***en"
        assert described["allowed_user_id"] == "123"


class TestSessionPersistenceOnDisk:
    def test_a_missing_file_leaves_the_state_empty(self, frontend):
        frontend._load_sessions()
        assert frontend._session_tokens == {}

    def test_a_corrupt_file_leaves_the_state_empty(self, frontend, monkeypatch):
        from claude_on_the_fly import telegram as telegram_mod

        telegram_mod.SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        telegram_mod.SESSIONS_FILE.write_text("{not json")
        frontend._load_sessions()
        assert frontend._session_tokens == {}

    def test_a_file_that_is_not_a_mapping_is_ignored(self, frontend):
        from claude_on_the_fly import telegram as telegram_mod

        telegram_mod.SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        telegram_mod.SESSIONS_FILE.write_text('["not", "a", "mapping"]')
        frontend._load_sessions()
        assert frontend._session_tokens == {}

    def test_a_saved_token_is_pushed_onto_the_orchestrator(self, frontend):
        """So the workspace suffix and session UUID resume in step after a restart."""
        from claude_on_the_fly import telegram as telegram_mod

        telegram_mod.SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        telegram_mod.SESSIONS_FILE.write_text('{"42": "20260730-120000"}')
        orchestrator = MagicMock()
        frontend._orchestrator = orchestrator
        frontend._load_sessions()
        assert frontend._session_tokens == {42: "20260730-120000"}
        orchestrator.set_session_token.assert_called_once_with(42, "20260730-120000")

    def test_a_save_that_fails_is_logged_not_raised(
        self, frontend, monkeypatch, caplog
    ):
        """Losing the resume hint is worth a log line, not the turn."""
        frontend._session_tokens = {42: "20260730-120000"}

        def replace_fails(*_args, **_kwargs):
            raise OSError("read-only filesystem")

        # The save is an atomic tmp-file + os.replace; fail the replace.
        monkeypatch.setattr("claude_on_the_fly.telegram.os.replace", replace_fails)
        with caplog.at_level("ERROR", logger="claude_on_the_fly.telegram"):
            frontend._save_sessions()
        assert "failed to persist sessions" in "\n".join(
            r.getMessage() for r in caplog.records
        )


class TestPhotoSendWithoutAnApp:
    async def test_no_app_means_fall_back_to_a_document(self, frontend):
        """False routes the caller to the document path rather than dropping the
        attachment, which is what the user would actually notice."""
        frontend._app = None
        assert await frontend._try_send_photo(99, Path("shot.png"), b"bytes") is False


class TestSenderIdentity:
    def test_it_is_the_chat_id(self, frontend):
        """Telegram is always a DM, so the chat is the person."""
        assert frontend.sender_identity(99) == "99"


class TestAllowedUserIdIsRereadNotCached:
    """Re-read per update so revoking access takes effect without a restart.
    A junk edit must not widen access or lock the operator out."""

    def test_a_valid_edit_takes_effect_immediately(self, frontend, monkeypatch):
        monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "456")
        assert frontend._current_allowed_user_id() == 456

    def test_an_unparseable_value_fails_closed(self, frontend, monkeypatch, caplog):
        monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "not-an-id")
        with caplog.at_level("ERROR"):
            assert frontend._current_allowed_user_id() is None
        assert "not an integer" in caplog.text


class TestDownloadCleanup:
    async def test_a_failed_download_leaves_no_temp_file(
        self, frontend, tmp_path, monkeypatch
    ):
        """The temp file sits in the agent's own workspace, so an abandoned one
        is visible to the agent and to the next listing."""
        workspace = tmp_path / "ws"
        monkeypatch.setattr(
            "claude_on_the_fly.telegram.DATA_DIR",
            tmp_path / "home" / ".claude-on-the-fly",
        )
        monkeypatch.setattr(
            frontend, "workspace_name", lambda _chat_id: "telegram/probe"
        )

        class _File:
            async def download_to_drive(self, _path):
                raise OSError("connection reset")

        class _Bot:
            async def get_file(self, _file_id):
                return _File()

        frontend._app = SimpleNamespace(bot=_Bot())
        with pytest.raises(OSError, match="connection reset"):
            await frontend._save_file(1, "file-id", "report.pdf")

        target = (
            tmp_path / "home" / ".claude-on-the-fly" / "workspaces" / "telegram/probe"
        )
        assert [p.name for p in target.iterdir()] == ["inbox"]
        assert list((target / "inbox").iterdir()) == []
        assert workspace.exists() is False


def test_telegram_does_not_implement_send_progress():
    """Interim progress is Slack-only; Telegram behaves exactly as before."""
    assert TelegramFrontend.send_progress is Frontend.send_progress


# ---------------------------------------------------------------------------
# Pending-turn routing
# ---------------------------------------------------------------------------


class TestRouteForAndRestore:
    def test_a_chat_with_no_pinned_session_journals_nothing(
        self, frontend: TelegramFrontend
    ) -> None:
        """A Telegram chat id is the address, so nothing has to be carried to
        reach the conversation again."""
        assert frontend.route_for(1) == {}

    def test_a_pinned_new_token_is_journaled(self, frontend: TelegramFrontend) -> None:
        """It decides the workspace folder, and `_load_sessions` only runs once
        `start` does -- which is after pending turns are replayed."""
        frontend._session_tokens[1] = "20260606-123412"

        assert frontend.route_for(1) == {"session_token": "20260606-123412"}

    def test_restoring_puts_the_token_back_before_the_replay(
        self, frontend: TelegramFrontend
    ) -> None:
        frontend.restore_route(1, {"session_token": "20260606-123412"})

        assert frontend._session_tokens[1] == "20260606-123412"
        # The workspace the replayed turn will use matches the one it was in.
        assert frontend.workspace_name(1) == "telegram/1"
        assert frontend.legacy_workspace(1) == (
            "telegram/1-20260606-123412",
            "20260606-123412",
        )

    @pytest.mark.parametrize("route", [{}, {"session_token": ""}, {"session_token": 7}])
    def test_a_route_without_a_usable_token_leaves_the_base_session(
        self, frontend: TelegramFrontend, route
    ) -> None:
        frontend.restore_route(1, route)

        assert 1 not in frontend._session_tokens
        assert frontend.workspace_name(1) == "telegram/1"
