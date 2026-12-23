"""Tests for claude_on_the_fly.slack module."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from slack_sdk.errors import SlackApiError

from claude_on_the_fly import settings
from claude_on_the_fly import slack as slack_mod
from claude_on_the_fly.agent import Response
from claude_on_the_fly.protocol import LegacyWorkspace
from claude_on_the_fly.slack import (
    CONTINUE_COMMAND,
    DEFAULT_JOB_COMMAND,
    DEFAULT_REPLY_SOFT_LIMIT,
    JOB_LIST_LIMIT,
    RATE_LIMIT_RETRIES,
    TIMEOUT_RETRIES,
    SlackFrontend,
    _render_job_list,
    _reply_messages,
    _session_key,
    _split_blocks,
)
from claude_on_the_fly.slack_mrkdwn import (
    SLACK_MARKDOWN_LIMIT,
    SLACK_MESSAGE_CHAR_LIMIT,
    SLACK_TEXT_FIELD_BYTES,
    fit_text_field,
)
from claude_on_the_fly.slack_watermarks import SlackWatermarks
from claude_on_the_fly.source_event import ButtonPress

# ---------------------------------------------------------------------------
# _reply_messages
# ---------------------------------------------------------------------------


class TestReplyMessages:
    """The body ships as Markdown for Slack to parse, not as pre-cooked mrkdwn.

    Slack's `markdown` block gives back a real `rich_text_list` that indents and
    a real `table`. Converting first would flatten both, which is what the old
    `section` path did.

    A message cap sits below the per-block cap, so a long reply becomes several
    messages, and the footer and buttons close the last one only.
    """

    def test_body_is_a_markdown_block(self):
        text, blocks = _reply_messages("hello", Response(body="hello"))[0]
        assert text == "hello"
        assert blocks[0] == {"type": "markdown", "text": "hello"}

    def test_nested_list_reaches_slack_unconverted(self):
        body = "- top\n  - child"
        _, blocks = _reply_messages(body, Response(body=body))[0]
        assert blocks[0]["text"] == body

    def test_table_is_not_flattened_into_a_code_fence(self):
        body = "| a | b |\n| --- | --- |\n| 1 | 2 |"
        _, blocks = _reply_messages(body, Response(body=body))[0]
        assert blocks[0]["text"] == body
        assert "```" not in blocks[0]["text"]

    def test_bold_keeps_its_markdown_spelling(self):
        _, blocks = _reply_messages("**bold**", Response(body="**bold**"))[0]
        assert blocks[0]["text"] == "**bold**"

    def test_a_long_body_goes_out_as_several_messages(self):
        body = "x" * (SLACK_MESSAGE_CHAR_LIMIT + 10)
        messages = _reply_messages(body, Response(body=body))
        assert len(messages) == 2
        assert "".join(blocks[0]["text"] for _, blocks in messages) == body
        for _, blocks in messages:
            assert [b["type"] for b in blocks] == ["markdown"]

    def test_each_message_carries_its_own_text(self):
        """`text` is the fallback Slack shows for a message, so a part must not
        claim the whole reply. The fallback is fitted under chat.update's
        4,000-byte cap, so a long part's text is a prefixed truncation of its
        markdown block rather than a copy."""
        body = "".join(f"line {i}\n\n" for i in range(800))
        messages = _reply_messages(body, Response(body=body))
        assert len(messages) > 1
        for text, blocks in messages:
            assert len(text.encode()) <= SLACK_TEXT_FIELD_BYTES
            chunk = blocks[0]["text"]
            assert text == fit_text_field(chunk)

    def test_a_short_part_keeps_its_text_whole(self):
        body = "just a line"
        [text, blocks] = _reply_messages(body, Response(body=body))[0]
        assert text == body == blocks[0]["text"]

    def test_footer_closes_the_last_message_only(self):
        body = "x" * (SLACK_MESSAGE_CHAR_LIMIT + 10)
        response = Response(body=body, cost=0.01, model="sonnet")
        messages = _reply_messages(body, response)
        types = [[b["type"] for b in blocks] for _, blocks in messages]
        assert types[0] == ["markdown"]
        assert "context" in types[-1]

    def test_buttons_ride_the_last_message_only(self):
        body = "x" * (SLACK_MESSAGE_CHAR_LIMIT + 10)
        response = Response(body=body, suggestions=["more", "stop"])
        messages = _reply_messages(body, response)
        actions = [
            b for _, blocks in messages for b in blocks if b["type"] == "actions"
        ]
        assert len(actions) == 1
        assert [b["type"] for b in messages[-1][1]][-1] == "actions"

    def test_no_suggestions_means_no_actions_block(self):
        messages = _reply_messages("hello", Response(body="hello"))
        assert not any(b["type"] == "actions" for b in messages[0][1])


# ---------------------------------------------------------------------------
# _split_blocks
# ---------------------------------------------------------------------------


class TestSplitBlocks:
    def test_single_chunk_under_limit(self):
        text = "hello world"
        assert _split_blocks(text) == ["hello world"]

    def test_multiple_chunks_split_on_line_boundaries(self):
        line = "x" * (SLACK_MARKDOWN_LIMIT - 1000)
        text = f"{line}\n{line}"
        result = _split_blocks(text)
        assert len(result) == 2
        assert result[0] == line
        # The newline the split consumed rides with the following chunk, so the
        # chunks still reassemble into exactly the input.
        assert result[1] == f"\n{line}"
        assert "".join(result) == text

    def test_very_long_single_line_is_sliced_not_truncated(self):
        """A line over the limit used to be cut to line[:LIMIT] with the tail
        dropped — no error, no log, and nothing in the output saying so."""
        text = "a" * (SLACK_MARKDOWN_LIMIT + 500)
        result = _split_blocks(text)
        assert len(result) == 2
        assert all(len(chunk) <= SLACK_MARKDOWN_LIMIT for chunk in result)
        assert "".join(result) == text

    def test_empty_text_returns_list_with_empty_string(self):
        assert _split_blocks("") == [""]

    def test_exact_limit_not_split(self):
        text = "a" * SLACK_MARKDOWN_LIMIT
        assert _split_blocks(text) == [text]

    def test_multiline_accumulation(self):
        lines = ["short line"] * 10
        text = "\n".join(lines)
        result = _split_blocks(text)
        assert len(result) == 1
        assert result[0] == text

    def test_long_line_after_chunk_flushes_previous(self):
        short = "hello"
        long_line = "b" * (SLACK_MARKDOWN_LIMIT + 100)
        text = f"{short}\n{long_line}"
        result = _split_blocks(text)
        assert result[0] == short
        assert all(len(chunk) <= SLACK_MARKDOWN_LIMIT for chunk in result)

    def test_a_table_is_not_cut_at_a_row_boundary(self):
        """A table cut at a row boundary loses its header row, and Slack renders
        the rows below the split as plain text."""
        text = "intro line\n| a | b |\n| --- | --- |\n| 1 | 2 |\n| 3 | 4 |\noutro line"
        chunks = _split_blocks(text, limit=60)
        holders = [chunk for chunk in chunks if "| a | b |" in chunk]
        assert len(holders) == 1
        assert "| 3 | 4 |" in holders[0]

    def test_a_fence_that_fits_is_not_cut_at_a_blank_line_inside_it(self):
        text = "x" * 10 + "\n```\n" + "a" * 10 + "\n\n" + "b" * 10 + "\n```"
        chunks = _split_blocks(text, limit=30)
        # The fence does not fit beside the prose, so the split lands before it
        # opens rather than on the blank line inside it.
        assert chunks[0] == "x" * 10

    def test_a_fence_that_fits_beside_the_prose_is_kept_whole(self):
        text = "before\n```\nline one\nline two\n```\nafter"
        chunks = _split_blocks(text, limit=30)
        holders = [chunk for chunk in chunks if "```" in chunk]
        assert len(holders) == 1
        assert "line two" in holders[0]

    def test_a_block_boundary_beats_a_later_line_boundary(self):
        first, second, third = "x" * 20, "y" * 20, "z" * 20
        text = f"{first}\n\n{second}\n{third}"
        assert _split_blocks(text, limit=55) == [
            f"{first}\n",
            f"\n{second}\n{third}",
        ]

    def test_a_table_longer_than_the_limit_is_still_cut(self):
        rows = "\n".join(f"| row {i} | value {i} |" for i in range(20))
        text = f"| a | b |\n| --- | --- |\n{rows}"
        chunks = _split_blocks(text, limit=100)
        assert len(chunks) > 1
        assert all(len(chunk) <= 100 for chunk in chunks)
        assert "".join(chunks) == text


# ---------------------------------------------------------------------------
# _session_key
# ---------------------------------------------------------------------------


class TestSessionKey:
    def test_same_inputs_same_key(self):
        assert _session_key("C123", "1234.5678") == _session_key("C123", "1234.5678")

    def test_different_channel_different_key(self):
        assert _session_key("C123", "1234.5678") != _session_key("C999", "1234.5678")

    def test_none_thread_ts_uses_root(self):
        """None thread_ts hashes as 'root', producing a stable key."""
        key_none = _session_key("C123", None)
        assert isinstance(key_none, int)
        # Deterministic: None always maps to the same key
        assert key_none == _session_key("C123", None)
        # Different from a real thread_ts
        assert key_none != _session_key("C123", "1234.5678")

    def test_returns_int(self):
        assert isinstance(_session_key("C123", "ts"), int)

    def test_different_thread_ts_different_key(self):
        assert _session_key("C123", "111.222") != _session_key("C123", "333.444")


# ---------------------------------------------------------------------------
# SlackFrontend.__init__
# ---------------------------------------------------------------------------


class TestSlackFrontendInit:
    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_user_id_in_allowed_ids(self, mock_app_cls):
        frontend = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        assert "U_SELF" in frontend._allowed_user_ids

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_user_id_added_to_existing_allowed(self, mock_app_cls):
        frontend = SlackFrontend(
            "xapp-tok", "xoxp-tok", "U_SELF", allowed_user_ids={"U_OTHER"}
        )
        assert "U_SELF" in frontend._allowed_user_ids
        assert "U_OTHER" in frontend._allowed_user_ids

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_empty_allowed_still_contains_user_id(self, mock_app_cls):
        frontend = SlackFrontend(
            "xapp-tok", "xoxp-tok", "U_SELF", allowed_user_ids=set()
        )
        assert frontend._allowed_user_ids == {"U_SELF"}

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_wildcard_sets_allow_all_flag(self, mock_app_cls):
        frontend = SlackFrontend(
            "xapp-tok", "xoxp-tok", "U_SELF", allowed_user_ids={"*"}
        )
        assert frontend._allow_all_senders is True

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_silent_sender_ids_default_empty(self, mock_app_cls):
        frontend = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        assert frontend._silent_sender_ids == set()

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_no_wildcard_keeps_allow_all_off(self, mock_app_cls):
        frontend = SlackFrontend(
            "xapp-tok", "xoxp-tok", "U_SELF", allowed_user_ids={"U_OTHER"}
        )
        assert frontend._allow_all_senders is False

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_user_token_keeps_self_events(self, mock_app_cls):
        frontend = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        assert frontend._is_bot_token is False
        _, kwargs = mock_app_cls.call_args
        assert kwargs["ignoring_self_events_enabled"] is False

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_bot_token_ignores_self_events(self, mock_app_cls):
        frontend = SlackFrontend("xapp-tok", "xoxb-tok", "U_SELF")
        assert frontend._is_bot_token is True
        _, kwargs = mock_app_cls.call_args
        assert kwargs["ignoring_self_events_enabled"] is True

    def test_rate_limited_calls_are_retried(self):
        """A real client, because the point is what slack_sdk ships by default:
        one handler, for connection errors. A 429 is not one, so without this the
        reaction or the menu edit is dropped and only logged."""
        frontend = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        handlers = {type(h).__name__: h for h in frontend._app.client.retry_handlers}
        assert "AsyncRateLimitErrorRetryHandler" in handlers
        assert (
            handlers["AsyncRateLimitErrorRetryHandler"].max_retry_count
            == RATE_LIMIT_RETRIES
        )

    def test_timed_out_calls_are_retried(self):
        """The default connection handler covers disconnects, not timeouts: an
        aiohttp 30 s timeout raised asyncio.TimeoutError with no message and the
        reply was dropped after one try (2026-10-26)."""
        frontend = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        handlers = {type(h).__name__: h for h in frontend._app.client.retry_handlers}
        assert "AsyncTimeoutRetryHandler" in handlers
        assert handlers["AsyncTimeoutRetryHandler"].max_retry_count == TIMEOUT_RETRIES


class TestAsyncTimeoutRetryHandler:
    @staticmethod
    def _request():
        from slack_sdk.http_retry.request import HttpRequest

        return HttpRequest(
            method="POST",
            url="https://slack.com/api/chat.postMessage",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    @pytest.mark.asyncio
    async def test_retries_timeout(self):
        from slack_sdk.http_retry.state import RetryState

        handler = slack_mod.AsyncTimeoutRetryHandler()
        retry = await handler.can_retry_async(
            state=RetryState(),
            request=self._request(),
            error=TimeoutError(),
        )
        assert retry is True

    @pytest.mark.asyncio
    async def test_stops_after_max_retries(self):
        from slack_sdk.http_retry.state import RetryState

        handler = slack_mod.AsyncTimeoutRetryHandler(max_retry_count=1)
        retry = await handler.can_retry_async(
            state=RetryState(current_attempt=1),
            request=self._request(),
            error=TimeoutError(),
        )
        assert retry is False

    @pytest.mark.asyncio
    async def test_ignores_other_errors(self):
        from slack_sdk.http_retry.state import RetryState

        handler = slack_mod.AsyncTimeoutRetryHandler()
        retry = await handler.can_retry_async(
            state=RetryState(),
            request=self._request(),
            error=ValueError("bad"),
        )
        assert retry is False


# ---------------------------------------------------------------------------
# workspace_name / sender_name / channel_context
# ---------------------------------------------------------------------------


class TestMetadataAccessors:
    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_workspace_name_default(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        assert fe.workspace_name(999) == "slack/999"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_workspace_name_cached(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        fe._workspace_names[42] = "dm-user-123"
        assert fe.workspace_name(42) == "slack/dm-user-123"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_display_label_names_a_channel(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        fe._workspace_names[42] = "channel/C1"
        fe._channel_names[42] = "general"
        assert fe.display_label(42) == "slack/channel/C1 #general"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_display_label_names_the_person_in_a_dm(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        fe._workspace_names[42] = "dm/U9"
        fe._sender_names[42] = "hoss"
        assert fe.display_label(42) == "slack/dm/U9 hoss"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_display_label_falls_back_to_the_id_alone(self, mock_app_cls):
        """A DM before the message path has learned who is talking, and a
        channel whose name lookup failed (the id is stored as the name)."""
        fe = SlackFrontend("xapp", "xoxp", "U1")
        fe._workspace_names[1] = "dm/U9"
        fe._workspace_names[2] = "channel/C99"
        fe._channel_names[2] = "C99"
        assert fe.display_label(1) == "slack/dm/U9"
        assert fe.display_label(2) == "slack/channel/C99"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_display_label_labels_a_group_dm_by_kind(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        fe._workspace_names[42] = "mpim/G1"
        assert fe.display_label(42) == "slack/mpim/G1 group-dm"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_sender_name_default(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        assert fe.sender_name(999) == "unknown"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_sender_name_cached(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        fe._sender_names[42] = "hoss"
        assert fe.sender_name(42) == "hoss"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_channel_context_default(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        assert fe.channel_context(999) == "dm"

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_channel_context_cached(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        fe._channel_contexts[42] = "channel:#general (public)"
        assert fe.channel_context(42) == "channel:#general (public)"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def frontend(monkeypatch):
    with patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls:
        mock_app = MagicMock()
        mock_app.client = MagicMock()
        mock_app.client.chat_postMessage = AsyncMock()
        mock_app.client.chat_postEphemeral = AsyncMock()
        mock_app.client.users_info = AsyncMock()
        mock_app.client.conversations_info = AsyncMock()
        mock_app.client.conversations_members = AsyncMock()
        # Empty by default: a catch-up after an accepted message reads history.
        mock_app.client.conversations_history = AsyncMock(return_value={"messages": []})
        mock_app_cls.return_value = mock_app

        fe = SlackFrontend(
            "xapp-tok",
            "xoxp-tok",
            "U_SELF",
            allowed_user_ids={"U_ALLOWED"},
        )
        fe._on_message = AsyncMock()

        # Pre-populate users_info to avoid unrelated failures
        mock_app.client.users_info.return_value = {"user": {"name": "testuser"}}
        mock_app.client.conversations_info.return_value = {
            "channel": {"name": "general", "is_mpim": False, "is_private": False}
        }

        yield fe


# ---------------------------------------------------------------------------
# _ingest_event
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case",
    [
        "link",
        "error",
        "wrong_link",
        "silent",
        "bot",
        "wrong_route",
        "wrong_key",
        "other_thread",
    ],
)
async def test_parked_turn_privacy(frontend, case):
    from claude_on_the_fly.source_event import SourceEvent

    chat = _session_key("C1", "9.0" if case == "wrong_key" else "1.0")
    frontend._remember_session(chat, "C2" if case == "wrong_route" else "C1", "1.0")
    frontend._pinned_silent_sender_ids = {"U2", "B1"}
    source = SourceEvent(
        "slack",
        "C1",
        "2.0",
        "5.0" if case == "other_thread" else "1.0",
        "<thread_context>private</thread_context> [from-id: U1] <cotf-source-event>",
        user="U2" if case == "silent" else "U1",
        bot_id="B1" if case == "bot" else "",
    )
    link = "https://example.slack.com/archives/C1/p20?thread_ts=1.0&cid=C1"
    client = frontend._app.client
    client.chat_postMessage.return_value = {"ts": "3.0"}
    client.chat_getPermalink = AsyncMock(
        return_value={
            "permalink": link.replace("C1", "C2") if case == "wrong_link" else link
        },
        side_effect=RuntimeError("private") if case == "error" else None,
    )
    await frontend.notify_nudge(chat, source)
    if case in {"silent", "bot", "wrong_route", "wrong_key", "other_thread"}:
        client.chat_getPermalink.assert_not_awaited()
        client.chat_postMessage.assert_not_awaited()
        return
    client.chat_postMessage.assert_awaited_once()
    assert "3.0" in frontend._our_sent_timestamps
    sent = client.chat_postMessage.await_args.kwargs
    assert sent["channel"] == "C1" and sent["thread_ts"] == "1.0"
    assert not sent["unfurl_links"] and not sent["unfurl_media"]
    assert ("Original request" in sent["text"]) == (case == "link")
    assert all(
        tag not in sent["text"]
        for tag in ("private", "from-id", "thread_context", "cotf-", "C2")
    )


@pytest.mark.parametrize(
    "case",
    ["routed", "silent", "blocked", "unrouted", "wrong_key", "no_thread", "channel"],
)
async def test_parked_turn_without_a_source_still_gets_a_notice(frontend, case):
    """Suggestion taps, gated replays and pre-upgrade journal entries carry no
    source event. The person must still learn the request was parked, in the
    thread the journal restored, and never in another conversation."""
    from claude_on_the_fly.protocol import nudge_notice

    channel = "#general" if case == "channel" else "C1"
    chat = _session_key(channel, "9.0" if case == "wrong_key" else "1.0")
    if case != "unrouted":
        frontend._remember_session(
            chat, channel, None if case == "no_thread" else "1.0"
        )
    frontend._pinned_silent_sender_ids = {"U2"}
    frontend._pinned_blocked_senders = {"U3"}
    frontend._session_sender_ids[chat] = {"silent": "U2", "blocked": "U3"}.get(
        case, "U1"
    )
    client = frontend._app.client
    client.chat_postMessage.return_value = {"ts": "3.0"}
    client.chat_getPermalink = AsyncMock()

    await frontend.notify_nudge(chat, None)

    client.chat_getPermalink.assert_not_awaited()
    if case != "routed":
        client.chat_postMessage.assert_not_awaited()
        return
    client.chat_postMessage.assert_awaited_once_with(
        channel="C1",
        thread_ts="1.0",
        text=nudge_notice(),
        unfurl_links=False,
        unfurl_media=False,
    )
    assert "3.0" in frontend._our_sent_timestamps


class TestIngestEvent:
    @pytest.mark.parametrize(
        "slow_method", ["_fetch_thread_context", "_identify_session", "_save_files"]
    )
    async def test_concurrent_redelivery_dispatches_once(self, frontend, slow_method):
        event = {
            "ts": "200.0",
            "thread_ts": "100.0",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
            "text": "one request",
            "files": [{"id": "F1", "name": "note.txt"}],
        }
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def slow_lookup(*arguments):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return [] if slow_method == "_save_files" else "testuser"

        with (
            patch.object(
                frontend,
                "_fetch_thread_context",
                new_callable=AsyncMock,
                return_value="",
            ),
            patch.object(frontend, "_save_files", new_callable=AsyncMock),
            patch.object(frontend, slow_method, side_effect=slow_lookup),
        ):
            original = asyncio.create_task(frontend._ingest_event(dict(event)))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await frontend._ingest_event(dict(event))
            finally:
                release.set()
                await original

        frontend._on_message.assert_awaited_once()
        assert calls == 1
        assert f"D1:{event['ts']}" in frontend._processed_ts
        await frontend._ingest_event(dict(event))
        frontend._on_message.assert_awaited_once()

    @pytest.mark.parametrize("cancelled", [False, True])
    async def test_failed_ingestion_allows_redelivery(self, frontend, cancelled):
        event = {
            "ts": "200.0",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
            "text": "one request",
        }
        failure = asyncio.CancelledError if cancelled else RuntimeError
        with (
            patch.object(frontend, "_identify_session", side_effect=failure),
            pytest.raises(failure),
        ):
            await frontend._ingest_event(dict(event))

        assert event["ts"] not in frontend._processed_ts
        await frontend._ingest_event(dict(event))
        frontend._on_message.assert_awaited_once()

    async def test_a_handled_event_is_reported_to_the_orchestrator(self, frontend):
        frontend._orchestrator = MagicMock()
        frontend._orchestrator.note_handler_failure = AsyncMock()
        event = {
            "ts": "200.0",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
            "text": "one request",
        }

        with (
            patch.object(frontend, "_identify_session", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            await frontend._ingest_event(dict(event))
        frontend._orchestrator.note_handler_success.assert_not_called()
        (error,) = frontend._orchestrator.note_handler_failure.await_args.args
        assert isinstance(error, RuntimeError)

        await frontend._ingest_event(dict(event))
        frontend._orchestrator.note_handler_success.assert_called_once_with()

    async def test_different_event_runs_during_slow_ingestion(self, frontend):
        event = {
            "ts": "200.0",
            "thread_ts": "100.0",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
            "text": "first request",
        }
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_context(*arguments):
            entered.set()
            await release.wait()
            return "prior messages"

        with patch.object(frontend, "_fetch_thread_context", side_effect=slow_context):
            original = asyncio.create_task(frontend._ingest_event(dict(event)))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await frontend._ingest_event(
                    {**event, "ts": "201.0", "text": "second request"}
                )
                frontend._on_message.assert_awaited_once()
            finally:
                release.set()
                await original

        assert frontend._on_message.await_count == 2

    async def test_skips_non_allowed_subtype(self, frontend):
        await frontend._ingest_event({"subtype": "bot_message", "ts": "1"})
        frontend._on_message.assert_not_awaited()

    async def test_a_trusted_bot_is_the_sender_of_its_own_dm(self, frontend):
        """A bot post has no `user`, and an empty sender named `users//` in the
        prompt; once a restart dropped the empty journaled value the fallback
        was the numeric chat id. The bot id is what the allowlist trusted and
        what the DM workspace is named after, so it is the sender too."""
        frontend._pinned_allowed_bot_ids = {"B_ALERT"}
        event = {
            "subtype": "bot_message",
            "bot_id": "B_ALERT",
            "username": "Alerts",
            "ts": "1.1",
            "text": "deploy finished",
            "channel": "D_BOT",
            "channel_type": "im",
        }

        await frontend._ingest_event(event)

        frontend._on_message.assert_awaited_once()
        chat_id = frontend._on_message.await_args.args[0]
        assert frontend.sender_identity(chat_id) == "B_ALERT"
        assert frontend.workspace_name(chat_id) == "slack/dm/B_ALERT"
        assert frontend._session_metadata(chat_id)["sender_id"] == "B_ALERT"

    async def test_allows_file_share_subtype(self, frontend):
        event = {
            "subtype": "file_share",
            "ts": "1.1",
            "text": "check this",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
            "files": [
                {
                    "id": "F1",
                    "name": "screenshot.png",
                    "url_private_download": "https://files.slack.com/f1",
                }
            ],
        }
        with patch.object(
            frontend,
            "_save_files",
            new_callable=AsyncMock,
            return_value=["[File saved: screenshot.png]"],
        ):
            await frontend._ingest_event(event)
        frontend._on_message.assert_awaited_once()
        _, call_text = frontend._on_message.call_args[0]
        assert "[File saved: screenshot.png]" in call_text
        assert "check this" in call_text

    async def test_skips_own_message(self, frontend):
        frontend._our_sent_timestamps.append("1.0")
        await frontend._ingest_event({"ts": "1.0", "text": "hi", "channel": "C1"})
        frontend._on_message.assert_not_awaited()

    async def test_skips_already_processed(self, frontend):
        frontend._processed_ts.add("2.0")
        await frontend._ingest_event({"ts": "2.0", "text": "hi", "channel": "C1"})
        frontend._on_message.assert_not_awaited()

    async def test_skips_no_channel(self, frontend):
        await frontend._ingest_event({"ts": "3.0", "text": "hi"})
        frontend._on_message.assert_not_awaited()

    async def test_channel_skips_disallowed_sender(self, frontend):
        event = {
            "ts": "4.0",
            "text": "<@U_SELF> hello",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_RANDOM",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_not_awaited()

    async def test_channel_allows_any_sender_with_wildcard(self, frontend):
        frontend._pinned_allowed_user_ids = {"*"}
        event = {
            "ts": "4.1",
            "text": "<@U_SELF> hello",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_RANDOM",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_awaited_once()

    async def test_blocklist_wins_over_wildcard(self, frontend):
        frontend._pinned_allowed_user_ids = {"*"}
        frontend._pinned_blocked_senders = {"U_BANNED"}
        event = {
            "ts": "4.2",
            "text": "<@U_SELF> hello",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_BANNED",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_not_awaited()

    async def test_channel_skips_no_mention(self, frontend):
        event = {
            "ts": "5.0",
            "text": "hello no mention",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_SELF",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_not_awaited()

    async def test_an_untagged_channel_message_schedules_a_notice(
        self, frontend, monkeypatch
    ):
        """Dropped, but not silently, once the notice is switched on: a thread the
        bot is already in gets told it needs a tag. Posted later (see
        TestMentionNotice), never inline."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = _session_key("C1", "5.1")
        frontend._sessions[session_id] = ("C1", "5.1")
        frontend._mention_taggers[session_id] = {"U_ALLOWED"}
        event = {
            "ts": "5.2",
            "thread_ts": "5.1",
            "text": "and one more thing",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }

        await frontend._ingest_event(event)

        frontend._on_message.assert_not_awaited()
        frontend._app.client.chat_postMessage.assert_not_called()
        assert (session_id, "U_ALLOWED") in frontend._mention_notices
        frontend._cancel_mention_notice(session_id, "U_ALLOWED")

    async def test_an_untagged_message_in_an_unknown_thread_is_silent(self, frontend):
        """Ordinary channel chatter the bot was never part of. Answering it would make
        the bot talk in threads nobody invited it into."""
        event = {
            "ts": "5.4",
            "text": "unrelated chatter",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }

        await frontend._ingest_event(event)

        frontend._on_message.assert_not_awaited()
        frontend._app.client.chat_postMessage.assert_not_called()

    async def test_channel_strips_mention(self, frontend):
        event = {
            "ts": "6.0",
            "text": "<@U_SELF> do the thing",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_awaited_once()
        _, call_text = frontend._on_message.call_args[0]
        assert "<@U_SELF>" not in call_text
        assert "do the thing" in call_text

    async def test_skips_empty_text_after_processing(self, frontend):
        event = {
            "ts": "7.0",
            "text": "<@U_SELF>",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_not_awaited()

    async def test_dm_processes_without_mention(self, frontend):
        event = {
            "ts": "8.0",
            "text": "hello from dm",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_awaited_once()
        _, call_text = frontend._on_message.call_args[0]
        assert "hello from dm" in call_text

    async def test_dm_skips_disallowed_sender(self, frontend):
        event = {
            "ts": "8.1",
            "text": "hello from dm",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_RANDOM",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_not_awaited()

    async def test_mpim_skips_disallowed_sender(self, frontend):
        event = {
            "ts": "8.2",
            "text": "hello from mpim",
            "channel": "G1",
            "channel_type": "mpim",
            "user": "U_RANDOM",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_not_awaited()

    async def test_dm_allows_any_sender_with_wildcard(self, frontend):
        frontend._pinned_allowed_user_ids = {"*"}
        event = {
            "ts": "8.3",
            "text": "hello from dm",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_RANDOM",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_awaited_once()

    async def test_adds_ts_to_processed(self, frontend):
        event = {
            "ts": "9.0",
            "text": "hi",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        assert "D1:9.0" in frontend._processed_ts

    async def test_calls_on_message_with_session_id_and_text(self, frontend):
        event = {
            "ts": "10.0",
            "text": "ping",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        session_id, text = frontend._on_message.call_args[0]
        assert isinstance(session_id, int)
        assert "ping" in text
        assert '[from-id: U_ALLOWED] [display: "testuser"]' in text

    async def test_group_channel_type_requires_mention(self, frontend):
        event = {
            "ts": "11.0",
            "text": "no mention here",
            "channel": "G1",
            "channel_type": "group",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        frontend._on_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# notify_queued
# ---------------------------------------------------------------------------


class TestReactionVocabulary:
    def test_every_state_has_its_own_glyph(self):
        """Two states sharing a glyph is the failure the names exist to prevent: an
        interrupted turn wearing the queue's hourglass cannot be told from one
        merely waiting its turn, and a gated message wearing :eyes: cannot be told
        from one being worked on."""
        glyphs = [
            slack_mod.QUEUED_EMOJI,
            slack_mod.RUNNING_EMOJI,
            slack_mod.INTERRUPTED_EMOJI,
            slack_mod.GATED_EMOJI,
        ]
        assert len(set(glyphs)) == len(glyphs)


class TestContinueButtonRouting:
    """The button carries its own routing, so a tap outlives the process."""

    def test_round_trips_a_thread(self):
        value = slack_mod._continue_button_value("C1", "t1")
        assert slack_mod._parse_continue_value(value) == ("C1", "t1")

    def test_round_trips_a_channel_root(self):
        value = slack_mod._continue_button_value("C1", None)
        assert slack_mod._parse_continue_value(value) == ("C1", None)

    @pytest.mark.parametrize("value", ["", "|t1", "C1|t1|extra", "C1|t1|"])
    def test_malformed_values_are_refused(self, value):
        """A card can outlive the build that drew it, so a shape this code never
        wrote is dropped rather than guessed at."""
        assert slack_mod._parse_continue_value(value) is None


class TestNotifyQueued:
    async def test_reacts_with_hourglass_on_latest_pending(self, frontend):
        from collections import deque

        session_id = 42
        frontend._pending_msg[session_id] = deque([("C1", "90.0"), ("C1", "100.0")])
        frontend._app.client.reactions_add = AsyncMock()

        await frontend.notify_queued(session_id, 2)

        frontend._app.client.reactions_add.assert_awaited_once_with(
            channel="C1", timestamp="100.0", name="hourglass_flowing_sand"
        )
        # should NOT post a chat message
        frontend._app.client.chat_postMessage.assert_not_awaited()

    async def test_no_op_when_no_pending_message(self, frontend):
        frontend._app.client.reactions_add = AsyncMock()
        await frontend.notify_queued(99999, 1)
        frontend._app.client.reactions_add.assert_not_awaited()

    async def test_ingest_records_pending_msg(self, frontend):
        event = {
            "ts": "12.0",
            "text": "hi",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        session_id = _session_key("D1", "12.0")
        assert list(frontend._pending_msg[session_id]) == [("D1", "12.0")]


class TestNotifyStart:
    async def test_transitions_hourglass_to_eyes_on_oldest(self, frontend):
        from collections import deque

        session_id = 7
        frontend._pending_msg[session_id] = deque([("C1", "10.0"), ("C1", "20.0")])
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()

        await frontend.notify_start(session_id)

        # Both waiting marks come off the oldest message: it may have been queued
        # behind other work, interrupted by a restart, or both.
        assert [
            (c.kwargs["timestamp"], c.kwargs["name"])
            for c in frontend._app.client.reactions_remove.await_args_list
        ] == [
            ("10.0", slack_mod.QUEUED_EMOJI),
            ("10.0", slack_mod.INTERRUPTED_EMOJI),
        ]
        frontend._app.client.reactions_add.assert_awaited_once_with(
            channel="C1", timestamp="10.0", name=slack_mod.RUNNING_EMOJI
        )
        assert list(frontend._pending_msg[session_id]) == [("C1", "20.0")]
        assert frontend._in_flight[session_id] == ("C1", "10.0")

    async def test_no_op_when_no_pending(self, frontend):
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()
        await frontend.notify_start(99999)
        frontend._app.client.reactions_add.assert_not_awaited()
        frontend._app.client.reactions_remove.assert_not_awaited()

    async def test_no_pending_is_logged_at_warning(self, frontend, caplog):
        """A turn that reacts to nothing is the one trace of a dropped :eyes:.
        At debug it left none, so it could not be told from an API failure."""
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend.notify_start(99999)
        assert "no pending reaction msg for chat_id=99999" in caplog.text


class TestNotifyComplete:
    async def test_removes_eyes_from_in_flight(self, frontend):
        session_id = 7
        frontend._in_flight[session_id] = ("C1", "10.0")
        frontend._app.client.reactions_remove = AsyncMock()

        await frontend.notify_complete(session_id)

        frontend._app.client.reactions_remove.assert_awaited_once_with(
            channel="C1", timestamp="10.0", name="eyes"
        )
        assert session_id not in frontend._in_flight

    async def test_no_op_when_no_in_flight(self, frontend):
        frontend._app.client.reactions_remove = AsyncMock()
        await frontend.notify_complete(99999)
        frontend._app.client.reactions_remove.assert_not_awaited()


# ---------------------------------------------------------------------------
# send
# ---------------------------------------------------------------------------


class TestSend:
    async def test_noop_when_session_not_found(self, frontend):
        response = Response(body="hi")
        await frontend.send(999999, response)
        frontend._app.client.chat_postMessage.assert_not_awaited()

    async def test_posts_message_with_blocks(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")

        response = Response(body="hello", cost=0.01, model="sonnet")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}

        await frontend.send(session_id, response)

        call_kwargs = frontend._app.client.chat_postMessage.call_args[1]
        assert call_kwargs["channel"] == "C1"
        assert call_kwargs["thread_ts"] == "t1"
        blocks = call_kwargs["blocks"]
        assert any(b["type"] == "markdown" for b in blocks)
        assert any(b["type"] == "context" for b in blocks)

    async def test_a_long_reply_posts_one_message_per_part(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}
        body = "x" * (SLACK_MESSAGE_CHAR_LIMIT + 10)

        delivered = await frontend.send(session_id, Response(body=body))

        assert frontend._app.client.chat_postMessage.await_count == 2
        # The full body rides the markdown blocks; the `text` fallback of each
        # part is fitted under chat.update's 4,000-byte cap.
        posted = [
            call[1]["blocks"][0]["text"]
            for call in frontend._app.client.chat_postMessage.call_args_list
        ]
        assert "".join(posted) == body
        for call in frontend._app.client.chat_postMessage.call_args_list:
            assert len(call[1]["text"].encode()) <= SLACK_TEXT_FIELD_BYTES
        assert delivered == []

    async def test_footer_and_buttons_close_the_last_message_only(
        self, frontend, tmp_path, monkeypatch
    ):
        (tmp_path / "state").mkdir()
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path)
        frontend._app.client.chat_update = AsyncMock(return_value={"ok": True})
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}
        response = Response(
            body="x" * (SLACK_MESSAGE_CHAR_LIMIT + 10),
            cost=0.01,
            model="sonnet",
            suggestions=["more"],
        )

        await frontend.send(session_id, response)

        calls = frontend._app.client.chat_postMessage.call_args_list
        first = [b["type"] for b in calls[0][1]["blocks"]]
        last = [b["type"] for b in calls[-1][1]["blocks"]]
        assert first == ["markdown"]
        assert last == ["markdown", "context"]
        frontend._app.client.chat_update.assert_awaited_once()
        updated = frontend._app.client.chat_update.call_args.kwargs["blocks"]
        assert [b["type"] for b in updated] == ["markdown", "context", "actions"]

    async def test_every_part_records_its_timestamp(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.side_effect = [
            {"ok": True, "ts": "1.0"},
            {"ok": True, "ts": "2.0"},
        ]

        await frontend.send(
            session_id, Response(body="x" * (SLACK_MESSAGE_CHAR_LIMIT + 10))
        )

        assert "1.0" in frontend._our_sent_timestamps
        assert "2.0" in frontend._our_sent_timestamps

    async def test_a_failed_part_stops_the_rest(self, frontend, caplog):
        """The failure that cost a reply: Slack rejects one part and the send
        path drops the rest, so the log has to name the part that failed."""
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        posts: list[dict] = []

        async def post(**kwargs):
            posts.append(kwargs)
            if len(posts) == 2:
                raise SlackApiError(
                    "too long", {"ok": False, "error": "msg_blocks_too_long"}
                )
            return {"ok": True, "ts": "1.0"}

        frontend._app.client.chat_postMessage = AsyncMock(side_effect=post)
        body = "x" * 3000 + "\n\n" + "y" * 3000 + "\n\n" + "z" * 3000

        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            delivered = await frontend.send(session_id, Response(body=body))

        assert posts[0]["text"].startswith("x")
        assert posts[1]["text"].lstrip("\n").startswith("y")
        assert delivered == []
        assert "msg_blocks_too_long on part 2/3" in caplog.text

    async def test_an_uncovered_error_tells_the_user_to_report(self, frontend):
        """A code Slack returns that this frontend has no path for leaves the user
        with silence, so the notice names the code and asks for a report."""
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        posts: list[dict] = []

        async def post(**kwargs):
            posts.append(kwargs)
            if len(posts) == 1:
                raise SlackApiError(
                    "too long", {"ok": False, "error": "msg_blocks_too_long"}
                )
            return {"ok": True, "ts": "9.0"}

        frontend._app.client.chat_postMessage = AsyncMock(side_effect=post)

        await frontend.send(session_id, Response(body="hello"))

        assert posts[1]["channel"] == "C1"
        assert posts[1]["thread_ts"] == "t1"
        assert "msg_blocks_too_long" in posts[1]["text"]
        assert "Please report this" in posts[1]["text"]
        assert "9.0" in frontend._our_sent_timestamps

    async def test_the_notice_names_the_part_that_failed(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        posts: list[dict] = []

        async def post(**kwargs):
            posts.append(kwargs)
            if len(posts) == 2:
                raise SlackApiError("nope", {"ok": False, "error": "invalid_blocks"})
            return {"ok": True, "ts": "1.0"}

        frontend._app.client.chat_postMessage = AsyncMock(side_effect=post)
        body = "x" * 3000 + "\n\n" + "y" * 3000 + "\n\n" + "z" * 3000

        await frontend.send(session_id, Response(body=body))

        assert "part 2 of 3" in posts[2]["text"]

    async def test_a_notice_that_cannot_be_posted_is_logged_not_raised(
        self, frontend, caplog
    ):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=[
                SlackApiError("nope", {"ok": False, "error": "invalid_blocks"}),
                RuntimeError("socket reset"),
            ]
        )

        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            delivered = await frontend.send(session_id, Response(body="hello"))

        assert delivered == []
        assert "failed to post the failure notice" in caplog.text

    async def test_suppressed_bot_reply_omits_slack_post(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._in_flight_reply_suppressed[session_id] = True

        delivered = await frontend.send(session_id, Response(body="hi"))

        assert delivered == []
        frontend._app.client.chat_postMessage.assert_not_awaited()

    async def test_suppressed_bot_reply_marks_attachments_handled(
        self, frontend, tmp_path
    ):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._in_flight_reply_suppressed[session_id] = True
        report = tmp_path / "report.csv"
        report.write_text("data")

        delivered = await frontend.send(
            session_id, Response(body="hi", attachments=[report])
        )

        assert delivered == [report]
        frontend._app.client.chat_postMessage.assert_not_awaited()

    async def test_tools_footer_in_context_block(self, frontend, monkeypatch):
        monkeypatch.setenv("SLACK_STATS_MODE", "detailed")
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}

        response = Response(body="done", tool_counts={"Read": 1})
        await frontend.send(session_id, response)

        blocks = frontend._app.client.chat_postMessage.call_args[1]["blocks"]
        context_blocks = [b for b in blocks if b["type"] == "context"]
        assert len(context_blocks) >= 1
        tools_text = context_blocks[-1]["elements"][0]["text"]
        assert "Read" in tools_text

    async def test_tracks_sent_timestamp(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}

        await frontend.send(session_id, Response(body="hi"))
        assert "99.0" in frontend._our_sent_timestamps
        assert "C1:99.0" in frontend._processed_ts

    async def test_send_ok_false_logs_warning(self, frontend: SlackFrontend) -> None:
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {  # type: ignore[assignment]
            "ok": False,
            "error": "channel_not_found",
        }
        await frontend.send(session_id, Response(body="hi"))
        # Should not raise; error is logged

    async def test_handles_api_failure(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.side_effect = Exception("network")

        await frontend.send(session_id, Response(body="hi"))
        # Should not raise

    async def test_no_stats_block_when_no_stats(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "100"}

        response = Response(body="plain text")
        await frontend.send(session_id, response)

        blocks = frontend._app.client.chat_postMessage.call_args[1]["blocks"]
        assert not any(b["type"] == "context" for b in blocks)

    async def test_no_upload_when_no_attachments(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}
        frontend._app.client.files_upload_v2 = AsyncMock()

        await frontend.send(session_id, Response(body="hi"))
        frontend._app.client.files_upload_v2.assert_not_awaited()

    async def test_uploads_attachments_in_thread(self, frontend, tmp_path):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}
        frontend._app.client.files_upload_v2 = AsyncMock(return_value={"files": []})
        report = tmp_path / "report.csv"
        report.write_text("data")

        await frontend.send(session_id, Response(body="hi", attachments=[report]))

        call = frontend._app.client.files_upload_v2.call_args[1]
        assert call["channel"] == "C1"
        assert call["thread_ts"] == "t1"
        # File bytes are read off the event loop and passed as content, not a path.
        assert call["file"] == b"data"
        assert call["filename"] == "report.csv"

    async def test_returns_attachments_only_when_text_post_succeeds(
        self, frontend, tmp_path
    ):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.files_upload_v2 = AsyncMock(return_value={"files": []})
        report = tmp_path / "report.csv"
        report.write_text("data")

        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}
        delivered = await frontend.send(
            session_id, Response(body="hi", attachments=[report])
        )
        assert delivered == [report]

    async def test_returns_empty_when_text_post_fails(self, frontend, tmp_path):
        # The orchestrator archives whatever send() returns; a failed text post
        # must report nothing so the un-uploaded file isn't archived/lost.
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage = AsyncMock(side_effect=Exception("boom"))
        frontend._app.client.files_upload_v2 = AsyncMock()
        report = tmp_path / "report.csv"
        report.write_text("data")

        delivered = await frontend.send(
            session_id, Response(body="hi", attachments=[report])
        )
        assert delivered == []
        frontend._app.client.files_upload_v2.assert_not_awaited()

    async def test_records_upload_share_ts_as_echo_guard(self, frontend, tmp_path):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}
        frontend._app.client.files_upload_v2 = AsyncMock(
            return_value={"files": [{"shares": {"private": {"C1": [{"ts": "55.5"}]}}}]}
        )
        f = tmp_path / "a.txt"
        f.write_text("x")

        await frontend.send(session_id, Response(body="hi", attachments=[f]))
        assert "55.5" in frontend._our_sent_timestamps

    async def test_upload_failure_posts_notice_and_does_not_raise(
        self, frontend, tmp_path
    ):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}
        frontend._app.client.files_upload_v2 = AsyncMock(
            side_effect=SlackApiError(
                "no scope", {"ok": False, "error": "missing_scope"}
            )
        )
        report = tmp_path / "report.csv"
        report.write_text("x")

        await frontend.send(session_id, Response(body="hi", attachments=[report]))

        notices = [
            c
            for c in frontend._app.client.chat_postMessage.call_args_list
            if "missing_scope" in (c.kwargs.get("text") or "")
        ]
        assert len(notices) == 1
        assert notices[0].kwargs["thread_ts"] == "t1"


# ---------------------------------------------------------------------------
# send_progress
# ---------------------------------------------------------------------------


def _seed_progress_route(frontend, channel_type: str | None = "im") -> int:
    """Route + channel type + an ok response.

    The shared fixture's `chat_postMessage` has no `return_value`, so `resp["ts"]`
    would otherwise be a MagicMock; and its `conversations_info` stub answers with
    a channel that is neither an im nor an mpim, so an unseeded type cache
    resolves to "channel" and nothing posts.
    """
    session_id = _session_key("C1", "t1")
    frontend._sessions[session_id] = ("C1", "t1")
    if channel_type is not None:
        frontend._channel_types["C1"] = channel_type
    frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}
    frontend._app.client.chat_update = AsyncMock(return_value={"ok": True})
    frontend._app.client.chat_delete = AsyncMock(return_value={"ok": True})
    return session_id


class TestSendProgress:
    async def test_posts_a_context_block_into_the_thread(self, frontend):
        session_id = _seed_progress_route(frontend)

        await frontend.send_progress(session_id, "still working")

        kwargs = frontend._app.client.chat_postMessage.call_args.kwargs
        assert kwargs["channel"] == "C1"
        assert kwargs["thread_ts"] == "t1"
        assert kwargs["blocks"][0]["type"] == "context"
        assert kwargs["text"].startswith(slack_mod.INTERIM_PREFIX)
        assert "still working" in kwargs["blocks"][0]["elements"][0]["text"]

    async def test_records_the_ts_so_it_is_not_re_ingested(self, frontend):
        """Under a user token our own post comes back as an event, and `_catchup`
        re-reads it after a reconnect without passing Bolt's self-event filter."""
        session_id = _seed_progress_route(frontend)

        await frontend.send_progress(session_id, "working")
        assert "99.0" in frontend._our_sent_timestamps
        assert "C1:99.0" in frontend._processed_ts

        await frontend._ingest_event(
            {"ts": "99.0", "channel": "C1", "user": "U_ALLOWED", "text": "working"}
        )
        frontend._on_message.assert_not_awaited()

    async def test_does_not_count_against_the_reply_budget(self, frontend):
        """The budget is charged where a message becomes a turn, so neither the
        narration nor the reply that follows it spends anything on its own."""
        session_id = _seed_progress_route(frontend)

        for _ in range(3):
            await frontend.send_progress(session_id, "working")
        await frontend.send(session_id, Response(body="x"))
        assert frontend._reply_counts.get(session_id, 0) == 0

        await frontend._ingest_event(
            {
                "ts": "1.0",
                "text": "hi",
                "channel": "C1",
                "channel_type": "im",
                "thread_ts": "t1",
                "user": "U_ALLOWED",
            }
        )
        assert frontend._reply_counts[session_id] == 1

    async def test_a_group_dm_is_allowed(self, frontend):
        session_id = _seed_progress_route(frontend, "mpim")

        await frontend.send_progress(session_id, "working")

        frontend._app.client.chat_postMessage.assert_awaited_once()

    async def test_a_shared_channel_gets_no_progress(self, frontend, caplog):
        """Interim posts bypass the reply budget, so nothing would cap how much
        narration a heavy turn pushes at bystanders."""
        session_id = _seed_progress_route(frontend, "channel")

        with caplog.at_level("DEBUG", logger="claude_on_the_fly.slack"):
            await frontend.send_progress(session_id, "working")

        frontend._app.client.chat_postMessage.assert_not_awaited()
        assert "outside a DM/group DM" in caplog.text

    async def test_an_unknown_channel_type_gets_no_progress(self, frontend):
        """Fail-closed: a missed progress line costs one silent turn, a wrong one
        puts narration in a team channel."""
        session_id = _seed_progress_route(frontend, channel_type=None)
        frontend._app.client.conversations_info.side_effect = Exception("no such")

        await frontend.send_progress(session_id, "working")

        frontend._app.client.chat_postMessage.assert_not_awaited()

    async def test_no_session_posts_nothing(self, frontend):
        await frontend.send_progress(4242, "working")

        frontend._app.client.chat_postMessage.assert_not_awaited()

    async def test_silenced_sender_gets_no_progress(self, frontend):
        """A silent sender is contracted to get no reply; forwarding its narration
        would break that. The type cache is left empty on purpose, so the absent
        `conversations_info` call proves the cheap guard runs first."""
        session_id = _seed_progress_route(frontend, channel_type=None)
        frontend._in_flight_reply_suppressed[session_id] = True

        await frontend.send_progress(session_id, "working")

        frontend._app.client.chat_postMessage.assert_not_awaited()
        frontend._app.client.conversations_info.assert_not_awaited()

    async def test_markdown_is_converted(self, frontend):
        session_id = _seed_progress_route(frontend)

        await frontend.send_progress(session_id, "**bold**")

        assert (
            "*bold*" in frontend._app.client.chat_postMessage.call_args.kwargs["text"]
        )

    async def test_a_very_long_line_is_truncated_not_dropped(self, frontend):
        """One honest truncated line beats fourteen blocks of progress noise."""
        session_id = _seed_progress_route(frontend, "im")

        await frontend.send_progress(session_id, "x" * 5000)

        rendered = frontend._app.client.chat_postMessage.call_args.kwargs["blocks"][0][
            "elements"
        ][0]["text"]
        assert len(rendered) < slack_mod._BLOCK_TEXT_LIMIT + 100
        assert "more characters" in rendered
        assert "xxxxxxxxxx" in rendered

    async def test_a_slack_error_is_swallowed(self, frontend, caplog):
        session_id = _seed_progress_route(frontend)
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=SlackApiError("nope", {"ok": False, "error": "rate_limited"})
        )

        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            await frontend.send_progress(session_id, "working")

        assert "failed to post" in caplog.text

    async def test_the_second_chunk_is_appended_to_the_first_one(self, frontend):
        """The message is a timeline of the turn, so an edit keeps what it held."""
        session_id = _seed_progress_route(frontend)

        await frontend.send_progress(session_id, "still working")
        await frontend.send_progress(session_id, "still working, more")

        client = frontend._app.client
        client.chat_postMessage.assert_awaited_once()
        client.chat_update.assert_awaited_once()
        kwargs = client.chat_update.await_args.kwargs
        assert kwargs["channel"] == "C1"
        assert kwargs["ts"] == "99.0"
        rendered = kwargs["blocks"][0]["elements"][0]["text"]
        assert "still working" in rendered
        assert "still working, more" in rendered
        assert rendered.index("still working") < rendered.index("still working, more")
        assert kwargs["text"] == rendered

    async def test_a_third_chunk_keeps_both_earlier_ones(self, frontend):
        """The whole turn, not the last two gaps: the body grows, never rotates."""
        session_id = _seed_progress_route(frontend)

        for chunk in ("first", "second", "third"):
            await frontend.send_progress(session_id, chunk)

        rendered = frontend._app.client.chat_update.await_args.kwargs["blocks"][0][
            "elements"
        ][0]["text"]
        assert [word for word in ("first", "second", "third") if word in rendered] == [
            "first",
            "second",
            "third",
        ]

    async def test_a_body_over_the_block_character_cap_starts_a_new_message(
        self, frontend
    ):
        """A context block's text is capped at 2,900 characters. In ASCII that is
        the ceiling a growing body reaches first, well under the byte cap, and it
        is the one the old replace-only size check never looked at."""
        session_id = _seed_progress_route(frontend)
        client = frontend._app.client
        await frontend.send_progress(session_id, "x" * 2880)
        client.chat_postMessage.return_value = {"ok": True, "ts": "100.0"}

        await frontend.send_progress(session_id, "y" * 100)

        client.chat_update.assert_not_awaited()
        assert client.chat_postMessage.await_count == 2

    async def test_a_body_over_the_edit_byte_cap_starts_a_new_message(self, frontend):
        """`chat.update` rejects a `text` over 4,000 bytes with `msg_too_long`. CJK
        passes that byte cap long before the block's character cap, so a body that
        grew past it goes out as a new message rather than a cut-down edit."""
        session_id = _seed_progress_route(frontend)
        client = frontend._app.client
        # 3,600 bytes: a chunk that fits a message of its own and leaves the body
        # with no room for the next one.
        await frontend.send_progress(session_id, "進度" * 600)
        client.chat_postMessage.return_value = {"ok": True, "ts": "100.0"}

        await frontend.send_progress(session_id, "繼續" * 100)

        client.chat_update.assert_not_awaited()
        assert client.chat_postMessage.await_count == 2
        assert "繼續繼續" in client.chat_postMessage.await_args.kwargs["text"]
        await frontend.send_progress(session_id, "還在")
        assert client.chat_update.await_args.kwargs["ts"] == "100.0"

    async def test_one_chunk_too_big_for_any_message_is_cut_to_fit_one(self, frontend):
        """A chunk is bounded by both caps, so the message a full body rolls into
        always accepts it. Unbounded, it would arrive over the cap there too and
        every later chunk would roll again: a message per gap, which is what
        appending replaces."""
        session_id = _seed_progress_route(frontend)

        await frontend.send_progress(session_id, "進度" * 1400)

        posted = frontend._app.client.chat_postMessage.await_args.kwargs["text"]
        assert len(posted.encode("utf-8")) <= slack_mod.SLACK_TEXT_FIELD_BYTES
        assert posted.endswith("…")

    async def test_the_message_a_full_one_rolls_into_carries_only_the_new_chunk(
        self, frontend
    ):
        """Otherwise the body that did not fit is what the new message starts with,
        and it does not fit there either: every later chunk would roll again."""
        session_id = _seed_progress_route(frontend)
        client = frontend._app.client
        await frontend.send_progress(session_id, "x" * 2880)
        client.chat_postMessage.return_value = {"ok": True, "ts": "100.0"}

        await frontend.send_progress(session_id, "the newest chunk")

        posted = client.chat_postMessage.await_args.kwargs["text"]
        assert "the newest chunk" in posted
        assert "xxxxxxxxxx" not in posted
        await frontend.send_progress(session_id, "one more")
        grown = client.chat_update.await_args.kwargs["text"]
        assert client.chat_update.await_args.kwargs["ts"] == "100.0"
        assert "the newest chunk" in grown
        assert "one more" in grown

    async def test_end_progress_on_success_keeps_every_message_of_the_turn(
        self, frontend
    ):
        """The reply says what the agent concluded. Only these say how it got
        there, so a successful turn is exactly when the timeline is worth reading."""
        session_id = _seed_progress_route(frontend)
        client = frontend._app.client
        await frontend.send_progress(session_id, "開始")
        client.chat_postMessage.return_value = {"ok": True, "ts": "100.0"}
        await frontend.send_progress(session_id, "進度" * 1400)

        await frontend.end_progress(session_id, succeeded=True)

        client.chat_delete.assert_not_awaited()

    async def test_a_failed_edit_posts_a_fresh_message_and_edits_that_one_next(
        self, frontend, caplog
    ):
        """The message can be gone (deleted by a person) or refuse the edit. A
        progress line that cannot land in place still lands."""
        session_id = _seed_progress_route(frontend)
        client = frontend._app.client
        await frontend.send_progress(session_id, "one")
        client.chat_update.side_effect = SlackApiError(
            "gone", {"ok": False, "error": "message_not_found"}
        )
        client.chat_postMessage.return_value = {"ok": True, "ts": "100.0"}

        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend.send_progress(session_id, "two")

        assert client.chat_postMessage.await_count == 2
        assert "could not edit" in caplog.text
        # "one" stays in the message the edit could not reach, so the fresh one
        # starts from "two" rather than repeating a chunk already in the thread.
        assert "one" not in client.chat_postMessage.await_args.kwargs["text"]
        client.chat_update.side_effect = None
        await frontend.send_progress(session_id, "three")
        assert client.chat_update.await_args.kwargs["ts"] == "100.0"
        assert "two" in client.chat_update.await_args.kwargs["text"]

    async def test_end_progress_on_success_keeps_the_message(self, frontend):
        session_id = _seed_progress_route(frontend)
        await frontend.send_progress(session_id, "working")

        await frontend.end_progress(session_id, succeeded=True)

        frontend._app.client.chat_delete.assert_not_awaited()

    async def test_end_progress_on_failure_keeps_the_message(self, frontend):
        session_id = _seed_progress_route(frontend)
        await frontend.send_progress(session_id, "working")

        await frontend.end_progress(session_id, succeeded=False)

        frontend._app.client.chat_delete.assert_not_awaited()

    @pytest.mark.parametrize("succeeded", [True, False])
    async def test_a_new_turn_never_appends_to_an_earlier_turn_message(
        self, frontend, succeeded
    ):
        """Every turn keeps its message now, so this holds on both outcomes: one
        turn's timeline must not grow a later turn's narration onto its end."""
        session_id = _seed_progress_route(frontend)
        client = frontend._app.client
        await frontend.send_progress(session_id, "turn one")
        await frontend.end_progress(session_id, succeeded=succeeded)

        await frontend.send_progress(session_id, "turn two")

        client.chat_update.assert_not_awaited()
        assert client.chat_postMessage.await_count == 2
        assert "turn one" not in client.chat_postMessage.await_args.kwargs["text"]

    async def test_end_progress_without_a_message_does_nothing(self, frontend):
        session_id = _seed_progress_route(frontend)

        await frontend.end_progress(session_id, succeeded=True)

        frontend._app.client.chat_delete.assert_not_awaited()

    async def test_a_not_ok_response_records_nothing(self, frontend):
        session_id = _seed_progress_route(frontend)
        frontend._app.client.chat_postMessage.return_value = {
            "ok": False,
            "error": "channel_not_found",
        }

        await frontend.send_progress(session_id, "working")

        assert list(frontend._our_sent_timestamps) == []


class TestEndProgress:
    async def test_the_timeline_is_left_alone_by_default(self, frontend):
        session_id = _seed_progress_route(frontend)
        await frontend.send_progress(session_id, "working")

        await frontend.end_progress(session_id, succeeded=True)

        frontend._app.client.chat_update.assert_not_awaited()
        assert session_id not in frontend._progress_messages

    @pytest.mark.parametrize(
        ("succeeded", "label"), [(True, "✓ Completed"), (False, "■ Stopped")]
    )
    async def test_the_label_closes_the_newest_message(
        self, frontend, monkeypatch, succeeded, label
    ):
        monkeypatch.setenv("SLACK_PROGRESS_END_LABEL", "true")
        session_id = _seed_progress_route(frontend)
        await frontend.send_progress(session_id, "working")

        await frontend.end_progress(session_id, succeeded=succeeded)

        kwargs = frontend._app.client.chat_update.call_args.kwargs
        assert kwargs["ts"] == "99.0"
        assert kwargs["text"].endswith(f"working\n{label}")
        assert session_id not in frontend._progress_messages

    async def test_a_full_message_gets_no_label(self, frontend, monkeypatch):
        monkeypatch.setenv("SLACK_PROGRESS_END_LABEL", "true")
        session_id = _seed_progress_route(frontend)
        frontend._progress_messages[session_id] = [("C1", "99.0", "x" * 100_000)]

        await frontend.end_progress(session_id, succeeded=True)

        frontend._app.client.chat_update.assert_not_awaited()

    async def test_a_failed_edit_is_logged_not_raised(
        self, frontend, monkeypatch, caplog
    ):
        monkeypatch.setenv("SLACK_PROGRESS_END_LABEL", "true")
        session_id = _seed_progress_route(frontend)
        await frontend.send_progress(session_id, "working")
        frontend._app.client.chat_update = AsyncMock(
            side_effect=SlackApiError("nope", {"ok": False, "error": "msg_too_long"})
        )

        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend.end_progress(session_id, succeeded=True)

        assert "could not label" in caplog.text


# ---------------------------------------------------------------------------
# _resolve_sender
# ---------------------------------------------------------------------------


class TestResolveSender:
    async def test_returns_cached_name(self, frontend):
        frontend._user_name_cache["U_CACHED"] = "cached_user"
        result = await frontend._resolve_sender("U_CACHED")
        assert result == "cached_user"
        frontend._app.client.users_info.assert_not_awaited()

    async def test_calls_api_and_caches(self, frontend):
        frontend._app.client.users_info.return_value = {"user": {"name": "fresh_user"}}
        result = await frontend._resolve_sender("U_NEW")
        assert result == "fresh_user"
        assert frontend._user_name_cache["U_NEW"] == "fresh_user"

    async def test_returns_raw_id_on_failure(self, frontend):
        frontend._app.client.users_info.side_effect = Exception("api down")
        result = await frontend._resolve_sender("U_FAIL")
        assert result == "U_FAIL"
        assert "U_FAIL" not in frontend._user_name_cache


# ---------------------------------------------------------------------------
# _resolve_session_metadata
# ---------------------------------------------------------------------------


class TestResolveSessionMetadata:
    async def test_noop_if_already_resolved(self, frontend):
        frontend._workspace_names[42] = "already-set"
        await frontend._resolve_session_metadata(
            42, "hoss", "U_SENDER", "C1", "channel", "1.0"
        )
        frontend._app.client.conversations_info.assert_not_awaited()

    async def test_dm_sets_workspace_and_context(self, frontend):
        await frontend._resolve_session_metadata(
            100, "hoss", "U_SENDER", "D1", "im", "123.456"
        )
        assert frontend._workspace_names[100] == "dm/U_SENDER"
        assert frontend._legacy_workspace_names[100] == "dm-hoss-123-456"
        assert frontend._thread_keys[100] == "123-456"
        assert frontend._channel_contexts[100] == "dm (private)"
        assert frontend.legacy_workspace(100) == ("slack/dm-hoss-123-456", "123-456")

    async def test_dm_without_a_user_id_keys_on_the_channel(self, frontend):
        """A trusted bot's DM has no `user`; the im channel id is stable too."""
        await frontend._resolve_session_metadata(100, "bot", None, "D1", "im", "1.0")
        assert frontend._workspace_names[100] == "dm/D1"

    async def test_unresolved_session_has_no_legacy_workspace(self, frontend):
        assert frontend.legacy_workspace(404) is None

    async def test_two_messages_in_one_second_share_a_workspace_not_a_thread_key(
        self, frontend
    ):
        """`_session_key` hashes the full thread_ts, so sub-second-apart
        messages are separate sessions. They share the conversation's directory
        now, so the thread key is what keeps their attachments apart, and it must
        carry the fraction: Slack emits duplicate notifications inside one second
        routinely."""
        await frontend._resolve_session_metadata(
            101, "bot", "U_SENDER", "D1", "im", "1786342813.662689"
        )
        await frontend._resolve_session_metadata(
            102, "bot", "U_SENDER", "D1", "im", "1786342813.872239"
        )
        assert frontend._workspace_names[101] == frontend._workspace_names[102]
        assert frontend._thread_keys[101] != frontend._thread_keys[102]

    async def test_thread_ts_fraction_survives_in_a_channel_legacy_name(self, frontend):
        """The legacy name is the per-thread directory as it was written then,
        fraction included, or the migration would look for a directory that
        never existed."""
        frontend._app.client.conversations_info.return_value = {
            "channel": {"name": "general", "is_mpim": False, "is_private": False}
        }
        await frontend._resolve_session_metadata(
            203, "hoss", "U_SENDER", "C1", "channel", "1786342813.662689"
        )
        assert frontend._workspace_names[203] == "channel/C1"
        assert frontend._legacy_workspace_names[203] == "general-1786342813-662689"

    async def test_channel_resolves_name_and_visibility_public(self, frontend):
        frontend._app.client.conversations_info.return_value = {
            "channel": {"name": "general", "is_mpim": False, "is_private": False}
        }
        await frontend._resolve_session_metadata(
            200, "hoss", "U_SENDER", "C1", "channel", "1.0"
        )
        assert frontend._workspace_names[200] == "channel/C1"
        assert "general" in frontend._channel_contexts[200]
        assert "public" in frontend._channel_contexts[200]

    async def test_channel_resolves_private(self, frontend):
        frontend._app.client.conversations_info.return_value = {
            "channel": {"name": "secret", "is_mpim": False, "is_private": True}
        }
        await frontend._resolve_session_metadata(
            201, "hoss", "U_SENDER", "C2", "group", "1.0"
        )
        assert "private" in frontend._channel_contexts[201]

    async def test_mpim_resolves_members(self, frontend):
        frontend._app.client.conversations_info.return_value = {
            "channel": {"name": "mpdm-a-b", "is_mpim": True}
        }
        frontend._app.client.conversations_members.return_value = {
            "members": ["U_SELF", "U_OTHER"]
        }
        frontend._app.client.users_info.return_value = {"user": {"name": "other_user"}}
        await frontend._resolve_session_metadata(
            300, "hoss", "U_SENDER", "G1", "mpim", "1.0"
        )
        assert frontend._workspace_names[300] == "mpim/G1"
        assert frontend._legacy_workspace_names[300] == "mpdm-a-b-1-0"
        assert "group-dm" in frontend._channel_contexts[300]
        assert "other_user" in frontend._channel_contexts[300]

    async def test_api_failure_sets_fallback(self, frontend):
        frontend._app.client.conversations_info.side_effect = Exception("boom")
        await frontend._resolve_session_metadata(
            400, "hoss", "U_SENDER", "C99", "channel", "5.0"
        )
        assert frontend._workspace_names[400] == "channel/C99"
        assert frontend._legacy_workspace_names[400] == "C99-5-0"
        assert "C99" in frontend._channel_contexts[400]


# ---------------------------------------------------------------------------
# persona_source
# ---------------------------------------------------------------------------


class TestPersonaSource:
    """The keys `persona_source` hands to `agent.persona_for`. What those keys then
    resolve to is `TestPersonaFor` in test_agent.py."""

    def _keys(self, frontend, chat_id: int) -> tuple[str, ...]:
        with patch("claude_on_the_fly.slack.persona_for", return_value=None) as spy:
            assert frontend.persona_source(chat_id) is None
        return spy.call_args[0][1]

    async def test_a_channel_is_keyed_by_id_then_name(self, frontend):
        frontend._remember_session(200, "C1", "1.0")
        await frontend._resolve_session_metadata(
            200, "hoss", "U_SENDER", "C1", "channel", "1.0"
        )
        assert self._keys(frontend, 200) == ("C1", "general")

    async def test_an_unresolvable_channel_is_still_keyed_by_id(self, frontend):
        """Not by the sender: it is a channel whose name we could not read, and
        keying a channel on whoever spoke last would flip its persona mid-thread."""
        frontend._app.client.conversations_info.side_effect = Exception("boom")
        frontend._remember_session(400, "C99", "5.0")
        frontend._session_sender_ids[400] = "U_ALLOWED"
        await frontend._resolve_session_metadata(
            400, "hoss", "U_SENDER", "C99", "channel", "5.0"
        )
        assert self._keys(frontend, 400) == ("C99", "C99")

    async def test_a_dm_is_keyed_by_channel_then_sender_then_dm(self, frontend):
        frontend._remember_session(100, "D1", None)
        frontend._session_sender_ids[100] = "U_ALLOWED"
        await frontend._resolve_session_metadata(
            100, "hoss", "U_SENDER", "D1", "im", ""
        )
        assert self._keys(frontend, 100) == ("D1", "U_ALLOWED", "dm")

    async def test_a_group_dm_is_keyed_like_a_dm(self, frontend):
        frontend._app.client.conversations_info.return_value = {
            "channel": {"name": "mpdm-a-b", "is_mpim": True}
        }
        frontend._app.client.conversations_members.return_value = {"members": ["U_A"]}
        frontend._remember_session(300, "G1", "1.0")
        frontend._session_sender_ids[300] = "U_A"
        await frontend._resolve_session_metadata(
            300, "hoss", "U_SENDER", "G1", "mpim", "1.0"
        )
        assert self._keys(frontend, 300) == ("G1", "U_A", "dm")

    async def test_a_dm_with_no_known_sender_drops_that_key(self, frontend):
        """A message with no `user` field (a bot post) resolves the session without
        a sender id. The empty key must not reach the config lookup."""
        frontend._remember_session(101, "D2", None)
        await frontend._resolve_session_metadata(
            101, "hoss", "U_SENDER", "D2", "im", ""
        )
        assert self._keys(frontend, 101) == ("D2", "dm")

    def test_an_unknown_session_asks_for_the_dm_default(self, frontend):
        assert self._keys(frontend, 999) == ("dm",)

    async def test_the_resolved_file_is_returned(self, frontend, tmp_path):
        persona = tmp_path / "oncall.md"
        persona.write_text("# oncall")
        frontend._remember_session(200, "C1", "1.0")
        await frontend._resolve_session_metadata(
            200, "hoss", "U_SENDER", "C1", "channel", "1.0"
        )
        with patch("claude_on_the_fly.slack.persona_for", return_value=persona):
            assert frontend.persona_source(200) == persona

    async def test_a_forgotten_session_drops_its_channel_name(self, frontend):
        frontend._remember_session(200, "C1", "1.0")
        await frontend._resolve_session_metadata(
            200, "hoss", "U_SENDER", "C1", "channel", "1.0"
        )
        frontend._forget_session(200)
        assert 200 not in frontend._channel_names


# ---------------------------------------------------------------------------
# set_orchestrator
# ---------------------------------------------------------------------------


class TestSetOrchestrator:
    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_stores_orchestrator(self, mock_app_cls):
        from claude_on_the_fly.orchestrator import Orchestrator

        fe = SlackFrontend("xapp", "xoxp", "U1")
        orch = Orchestrator(fe, "slack")
        fe.set_orchestrator(orch)
        assert fe._orchestrator is orch

    @patch("claude_on_the_fly.slack.AsyncApp")
    def test_rejects_non_orchestrator(self, mock_app_cls):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        with pytest.raises(TypeError):
            fe.set_orchestrator(object())


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------


class TestStart:
    async def test_registers_handlers_and_starts_socket_mode(self, frontend):
        mock_on_message = AsyncMock()
        with patch(
            "claude_on_the_fly.slack.AsyncSocketModeHandler"
        ) as mock_handler_cls:
            mock_handler = AsyncMock()
            mock_handler_cls.return_value = mock_handler
            await frontend.start(mock_on_message)

        assert frontend._on_message is mock_on_message
        assert frontend._handler is mock_handler
        mock_handler.start_async.assert_awaited_once()

    async def test_event_handlers_registered(self, frontend):
        mock_on_message = AsyncMock()
        with patch(
            "claude_on_the_fly.slack.AsyncSocketModeHandler"
        ) as mock_handler_cls:
            mock_handler_cls.return_value = AsyncMock()
            await frontend.start(mock_on_message)

        frontend._app.event.assert_any_call({"type": "message"})
        # `hello` is a Socket Mode frame that Bolt never dispatches as an event;
        # it is heard on the client instead (see test_a_socket_hello_runs_catch_up).
        assert "hello" not in [c.args[0] for c in frontend._app.event.call_args_list]


# ---------------------------------------------------------------------------
# _on_hello
# ---------------------------------------------------------------------------


class TestOnHello:
    async def test_initial_connection_always_runs_catchup(self, frontend):
        """Stored failed events need it even when no watermark was restored."""
        frontend._connected_once = False
        with patch.object(frontend, "_catchup", new_callable=AsyncMock) as mock_catchup:
            await frontend._on_hello(event={}, say=None)
        assert frontend._connected_once is True
        mock_catchup.assert_awaited_once()

    async def test_initial_connection_runs_catchup_from_durable_watermark(
        self, frontend
    ):
        SlackWatermarks(slack_mod.DATA_DIR / "state" / "slack.watermarks.json").record(
            "D1", str(time.time()), "im"
        )
        with patch.object(frontend, "_catchup", new_callable=AsyncMock) as catchup:
            await frontend._on_hello(event={}, say=None)

        catchup.assert_awaited_once()
        assert frontend._active_channels["D1"]
        assert frontend._channel_types["D1"] == "im"

    async def test_initial_connection_ignores_stale_durable_watermark(self, frontend):
        SlackWatermarks(slack_mod.DATA_DIR / "state" / "slack.watermarks.json").record(
            "D1", "100.0", "im"
        )
        with patch.object(frontend, "_catchup", new_callable=AsyncMock):
            await frontend._on_hello(event={}, say=None)

        assert "D1" not in frontend._active_channels

    async def test_initial_catchup_ingests_only_the_unseen_history(self, frontend):
        previous_ts = str(time.time() - 10)
        own_reply_ts = str(time.time() - 8)
        missed_ts = str(time.time() - 5)
        path = slack_mod.DATA_DIR / "state" / "slack.watermarks.json"
        SlackWatermarks(path).record("D1", previous_ts, "im")
        frontend._processed_ts.add(previous_ts)
        frontend._remember_sent_timestamp(own_reply_ts)
        # Simulate a new process: both echo suppression and dedupe must survive
        # without the previous frontend's in-memory caches.
        frontend._our_sent_timestamps.clear()
        frontend._processed_events_cache = None
        frontend._app.client.conversations_history.return_value = {
            "messages": [
                {"ts": missed_ts, "text": "sent during restart", "user": "U_ALLOWED"},
                {"ts": own_reply_ts, "text": "our earlier reply", "user": "U_SELF"},
                {"ts": previous_ts, "text": "already handled", "user": "U_ALLOWED"},
            ]
        }

        await frontend._on_hello(event={}, say=None)

        frontend._on_message.assert_awaited_once()
        assert "sent during restart" in frontend._on_message.await_args.args[1]
        assert f"D1:{missed_ts}" in frontend._processed_ts
        frontend._app.client.conversations_history.assert_awaited_once_with(
            channel="D1",
            oldest=previous_ts,
            inclusive=False,
            limit=slack_mod.CATCHUP_PAGE_SIZE,
        )

    async def test_reconnection_triggers_catchup(self, frontend):
        frontend._connected_once = True
        with patch.object(frontend, "_catchup", new_callable=AsyncMock) as mock_catchup:
            await frontend._on_hello(event={}, say=None)
        mock_catchup.assert_awaited_once()


# ---------------------------------------------------------------------------
# _catchup
# ---------------------------------------------------------------------------


class TestCatchup:
    @pytest.fixture(autouse=True)
    def _no_age_limit(self, monkeypatch):
        """These use small literal timestamps. The window has its own test."""
        monkeypatch.setattr(slack_mod, "DEFAULT_MAX_AGE_SECONDS", float("inf"))

    async def test_empty_active_channels_returns_early(self, frontend):
        frontend._active_channels = {}
        await frontend._catchup()
        frontend._app.client.conversations_history.assert_not_awaited()

    async def test_fetches_history_and_ingests_sorted(self, frontend):
        frontend._active_channels = {"C1": "100.0"}
        frontend._channel_types["C1"] = "im"
        frontend._app.client.conversations_history.return_value = {
            "messages": [
                {"ts": "102.0", "text": "second"},
                {"ts": "101.0", "text": "first"},
            ]
        }
        with patch.object(
            frontend, "_ingest_event", new_callable=AsyncMock
        ) as mock_ingest:
            await frontend._catchup()

        assert mock_ingest.await_count == 2
        first_call_msg = mock_ingest.call_args_list[0][0][0]
        second_call_msg = mock_ingest.call_args_list[1][0][0]
        assert first_call_msg["ts"] == "101.0"
        assert second_call_msg["ts"] == "102.0"
        assert first_call_msg["channel"] == "C1"
        assert first_call_msg["channel_type"] == "im"

    async def test_empty_messages_skips_channel(self, frontend: SlackFrontend) -> None:
        """When conversations_history returns empty messages, continue to next channel."""
        frontend._active_channels = {"C1": "100.0", "C2": "200.0"}
        frontend._channel_types["C2"] = "im"
        frontend._app.client.conversations_history.side_effect = [  # type: ignore[assignment]
            {"messages": []},
            {"messages": [{"ts": "201.0", "text": "msg"}]},
        ]
        with patch.object(
            frontend, "_ingest_event", new_callable=AsyncMock
        ) as mock_ingest:
            await frontend._catchup()
        assert mock_ingest.await_count == 1

    async def test_api_failure_continues(self, frontend):
        frontend._active_channels = {"C1": "100.0", "C2": "200.0"}
        frontend._channel_types["C2"] = "im"
        frontend._app.client.conversations_history.side_effect = [
            Exception("network"),
            {"messages": [{"ts": "201.0", "text": "ok"}]},
        ]
        with patch.object(
            frontend, "_ingest_event", new_callable=AsyncMock
        ) as mock_ingest:
            await frontend._catchup()
        # Only C2 messages ingested (C1 failed)
        assert mock_ingest.await_count == 1


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


class TestStop:
    async def test_stop_cancels_recovery(self, frontend, tmp_path):
        from claude_on_the_fly.recover import serve

        task = asyncio.create_task(serve(frontend, tmp_path))
        frontend._recovery_task = task
        await asyncio.sleep(0)
        await frontend.stop()
        assert task.cancelled()

    async def test_closes_handler(self, frontend):
        mock_handler = AsyncMock()
        frontend._handler = mock_handler
        await frontend.stop()
        mock_handler.close_async.assert_awaited_once()

    async def test_noop_when_no_handler(self, frontend):
        frontend._handler = None
        await frontend.stop()  # should not raise


# ---------------------------------------------------------------------------
# send_typing
# ---------------------------------------------------------------------------


class TestSendTyping:
    async def test_send_typing_is_noop(self, frontend):
        # send_typing is a pass; just verify it doesn't raise
        await frontend.send_typing(12345)


# ---------------------------------------------------------------------------
# _resolve_mpim_members
# ---------------------------------------------------------------------------


class TestResolveMpimMembers:
    async def test_resolves_member_names_excluding_self(self, frontend):
        frontend._app.client.conversations_members.return_value = {
            "members": ["U_SELF", "U_A", "U_B"]
        }
        frontend._app.client.users_info.side_effect = [
            {"user": {"name": "alice"}},
            {"user": {"name": "bob"}},
        ]
        result = await frontend._resolve_mpim_members("G1")
        assert result == ["alice", "bob"]

    async def test_api_failure_returns_unknown(self, frontend):
        frontend._app.client.conversations_members.side_effect = Exception("boom")
        result = await frontend._resolve_mpim_members("G1")
        assert result == ["unknown"]


# ---------------------------------------------------------------------------
# File handling
# ---------------------------------------------------------------------------


class TestSaveFiles:
    async def test_downloads_and_returns_lines(self, frontend, tmp_path):
        frontend._workspace_names[42] = "test-ws"
        files = [
            {
                "id": "F1",
                "name": "doc.pdf",
                "url_private_download": "https://example.com/f1",
            },
            {
                "id": "F2",
                "name": "img.png",
                "url_private_download": "https://example.com/f2",
            },
        ]
        with (
            patch.object(frontend, "_workspace_path", return_value=tmp_path),
            patch.object(frontend, "_download_file", new_callable=AsyncMock) as mock_dl,
        ):
            result = await frontend._save_files(42, files)

        assert result == [
            "[File saved: inbox/doc.pdf]",
            "[File saved: inbox/img.png]",
        ]
        assert mock_dl.await_count == 2

    async def test_files_land_flat_in_the_inbox(self, frontend, tmp_path):
        files = [{"id": "F1", "name": "report.pdf", "url_private_download": "u"}]
        with (
            patch.object(frontend, "_workspace_path", return_value=tmp_path),
            patch.object(frontend, "_download_file", new_callable=AsyncMock) as dl,
        ):
            result = await frontend._save_files(42, files)
        assert result == ["[File saved: inbox/report.pdf]"]
        assert dl.await_args[0][1] == tmp_path / "inbox" / "report.pdf"

    async def test_a_second_upload_of_the_same_name_keeps_both(
        self, frontend, tmp_path
    ):
        """Every thread of a conversation shares the inbox, so two of them
        uploading `report.pdf` must not overwrite each other."""
        (tmp_path / "inbox").mkdir()
        (tmp_path / "inbox" / "report.pdf").write_text("the other thread's")
        files = [{"id": "F1", "name": "report.pdf", "url_private_download": "u"}]
        with (
            patch.object(frontend, "_workspace_path", return_value=tmp_path),
            patch.object(frontend, "_download_file", new_callable=AsyncMock) as dl,
        ):
            result = await frontend._save_files(42, files)
        assert result == ["[File saved: inbox/report-2.pdf]"]
        assert dl.await_args[0][1] == tmp_path / "inbox" / "report-2.pdf"

    async def test_skips_file_without_url(self, frontend, tmp_path):
        files = [{"id": "F1", "name": "no_url.txt"}]
        with patch.object(frontend, "_workspace_path", return_value=tmp_path):
            result = await frontend._save_files(42, files)
        assert result == []

    async def test_continues_on_download_failure(self, frontend, tmp_path):
        files = [
            {
                "id": "F1",
                "name": "bad.txt",
                "url_private_download": "https://example.com/bad",
            },
            {
                "id": "F2",
                "name": "good.txt",
                "url_private_download": "https://example.com/good",
            },
        ]
        with (
            patch.object(frontend, "_workspace_path", return_value=tmp_path),
            patch.object(
                frontend,
                "_download_file",
                new_callable=AsyncMock,
                side_effect=[Exception("network"), None],
            ),
        ):
            result = await frontend._save_files(42, files)
        assert result == ["[File saved: inbox/good.txt]"]

    async def test_fallback_name_when_name_missing(self, frontend, tmp_path):
        files = [{"id": "F99", "url_private_download": "https://example.com/f99"}]
        with (
            patch.object(frontend, "_workspace_path", return_value=tmp_path),
            patch.object(frontend, "_download_file", new_callable=AsyncMock),
        ):
            result = await frontend._save_files(42, files)
        assert result == ["[File saved: inbox/file_F99]"]


class TestDownloadFile:
    @staticmethod
    def _mock_aiohttp(content: bytes, content_type: str = "image/png"):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.content_type = content_type

        # Hand the body back in several chunks, the way a real socket does.
        async def _iter_chunked(size):
            for start in range(0, len(content), 4):
                yield content[start : start + 4]

        mock_resp.content.iter_chunked = _iter_chunked

        mock_get_ctx = MagicMock()
        mock_get_ctx.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_get_ctx.__aexit__ = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=mock_get_ctx)

        mock_client_ctx = MagicMock()
        mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_client_ctx.__aexit__ = AsyncMock(return_value=False)
        return mock_client_ctx, mock_session

    async def test_writes_bytes_to_dest(self, tmp_path):
        dest = tmp_path / "test.png"
        mock_ctx, mock_session = self._mock_aiohttp(b"fake image bytes")

        with patch(
            "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
        ):
            await SlackFrontend._download_file(
                "https://files.slack.com/f", dest, "xoxp-tok"
            )

        assert dest.read_bytes() == b"fake image bytes"
        mock_session.get.assert_called_once_with(
            "https://files.slack.com/f",
            headers={"Authorization": "Bearer xoxp-tok"},
            # Redirects are followed by hand so each hop is re-pinned
            # and the bearer token is stripped off Slack hosts.
            allow_redirects=False,
        )

    async def test_rejects_html_response(self, tmp_path):
        dest = tmp_path / "test.png"
        mock_ctx, _ = self._mock_aiohttp(b"<html>login</html>", "text/html")

        with (
            patch(
                "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
            ),
            pytest.raises(RuntimeError, match="got HTML"),
        ):
            await SlackFrontend._download_file(
                "https://files.slack.com/f", dest, "xoxp-tok"
            )

    async def test_rejects_empty_body(self, tmp_path):
        dest = tmp_path / "test.png"
        mock_ctx, _ = self._mock_aiohttp(b"", "image/png")

        with (
            patch(
                "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
            ),
            pytest.raises(RuntimeError, match="empty response"),
        ):
            await SlackFrontend._download_file(
                "https://files.slack.com/f", dest, "xoxp-tok"
            )

    async def test_a_download_over_the_cap_is_refused(self, tmp_path, monkeypatch):
        """The loop stops at the first chunk that crosses the cap, so an
        oversized body never lands in memory whole."""
        monkeypatch.setattr("claude_on_the_fly.slack.MAX_ATTACHMENT_BYTES", 8)
        dest = tmp_path / "big.bin"
        mock_ctx, _ = self._mock_aiohttp(b"x" * 9)

        with (
            patch(
                "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
            ),
            pytest.raises(ValueError, match="exceeds 8 bytes"),
        ):
            await SlackFrontend._download_file(
                "https://files.slack.com/f", dest, "xoxp-tok"
            )

        assert not dest.exists()

    async def test_keeps_every_byte_of_a_multi_chunk_body(self, tmp_path, monkeypatch):
        """A real socket delivers a large body in pieces. Mocks cannot show
        that, so serve one over loopback and compare the bytes. The loopback
        URL is not a Slack host, so the download pin is stubbed open for
        this one call -- the pin itself is covered by the hardening tests,
        and what is under test here is the streaming read."""
        from aiohttp import web

        monkeypatch.setattr(slack_mod, "_is_slack_download_url", lambda url: True)

        payload = bytes(range(256)) * 8192  # 2 MiB, far past one socket buffer

        async def handler(request):
            resp = web.StreamResponse(headers={"Content-Type": "application/zip"})
            await resp.prepare(request)
            for start in range(0, len(payload), 64 * 1024):
                await resp.write(payload[start : start + 64 * 1024])
            await resp.write_eof()
            return resp

        app = web.Application()
        app.router.add_get("/f.zip", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        dest = tmp_path / "f.zip"
        try:
            await SlackFrontend._download_file(
                f"http://127.0.0.1:{port}/f.zip", dest, "xoxp-tok"
            )
        finally:
            await runner.cleanup()

        assert dest.read_bytes() == payload

    async def test_replaces_symlink_without_writing_through_it(self, tmp_path):
        target = tmp_path / "outside.txt"
        target.write_text("original")
        dest = tmp_path / "uploaded.txt"
        dest.symlink_to(target)
        mock_ctx, _ = self._mock_aiohttp(b"new bytes")

        with patch(
            "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
        ):
            await SlackFrontend._download_file(
                "https://files.slack.com/f", dest, "xoxp-tok"
            )

        assert target.read_text() == "original"
        assert dest.read_bytes() == b"new bytes"
        assert not dest.is_symlink()


class TestIngestEventWithFiles:
    async def test_file_only_no_text(self, frontend):
        """File upload with no caption should still produce a message."""
        event = {
            "subtype": "file_share",
            "ts": "50.0",
            "text": "",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
            "files": [
                {
                    "id": "F1",
                    "name": "report.csv",
                    "url_private_download": "https://example.com/f1",
                }
            ],
        }
        with patch.object(
            frontend,
            "_save_files",
            new_callable=AsyncMock,
            return_value=["[File saved: report.csv]"],
        ):
            await frontend._ingest_event(event)
        frontend._on_message.assert_awaited_once()
        _, call_text = frontend._on_message.call_args[0]
        assert "[File saved: report.csv]" in call_text

    async def test_file_with_caption_in_channel(self, frontend):
        """File upload in channel with @mention and caption."""
        event = {
            "subtype": "file_share",
            "ts": "51.0",
            "text": "<@U_SELF> analyze this",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
            "files": [
                {
                    "id": "F1",
                    "name": "data.xlsx",
                    "url_private_download": "https://example.com/f1",
                }
            ],
        }
        with patch.object(
            frontend,
            "_save_files",
            new_callable=AsyncMock,
            return_value=["[File saved: data.xlsx]"],
        ):
            await frontend._ingest_event(event)
        frontend._on_message.assert_awaited_once()
        _, call_text = frontend._on_message.call_args[0]
        assert "[File saved: data.xlsx]" in call_text
        assert "analyze this" in call_text
        assert "<@U_SELF>" not in call_text


# ---------------------------------------------------------------------------
# _react / _unreact error handling
# ---------------------------------------------------------------------------


class TestReactErrorHandling:
    async def test_react_logs_warning_on_exception(self, frontend, caplog):
        frontend._app.client.reactions_add = AsyncMock(
            side_effect=Exception("rate_limited")
        )
        await frontend._react("C1", "100.0", "eyes")
        assert "react: failed to add" in caplog.text

    async def test_unreact_silently_ignores_no_reaction(self, frontend, caplog):
        frontend._app.client.reactions_remove = AsyncMock(
            side_effect=Exception("no_reaction")
        )
        await frontend._unreact("C1", "100.0", "eyes")
        assert "unreact: failed to remove" not in caplog.text

    async def test_unreact_logs_warning_on_other_exception(self, frontend, caplog):
        frontend._app.client.reactions_remove = AsyncMock(
            side_effect=Exception("rate_limited")
        )
        await frontend._unreact("C1", "100.0", "eyes")
        assert "unreact: failed to remove" in caplog.text


# ---------------------------------------------------------------------------
# _workspace_path
# ---------------------------------------------------------------------------


class TestWorkspacePath:
    @patch("claude_on_the_fly.slack.DATA_DIR", Path("/data"))
    def test_returns_data_dir_workspaces_path(self):
        fe = SlackFrontend("xapp", "xoxp", "U1")
        fe._workspace_names[42] = "my-ws"
        result = fe._workspace_path(42)
        assert result == Path("/data/workspaces/slack/my-ws")


# ---------------------------------------------------------------------------
# Forgot-to-tag notice (channel threads only)
# ---------------------------------------------------------------------------


class TestNoticeToggles:
    """Both notices ship off. An install that never opens config.yaml sees exactly
    what it saw before this feature existed."""

    def test_the_gate_notice_is_not_held_by_default(
        self, operator_settings, monkeypatch
    ):
        monkeypatch.delenv("SLACK_REPLY_LIMIT_NOTICE_SECONDS", raising=False)
        operator_settings.write_text("slack: {}\n")
        assert slack_mod.reply_limit_notice_seconds() == 0

    def test_the_mention_notice_is_off_by_default(self, operator_settings, monkeypatch):
        monkeypatch.delenv("SLACK_MENTION_NOTICE_SECONDS", raising=False)
        operator_settings.write_text("slack: {}\n")
        assert slack_mod.mention_notice_seconds() == 0

    def test_a_configured_mention_notice_is_used(self, operator_settings):
        operator_settings.write_text("slack:\n  mention_notice_seconds: 120\n")
        assert slack_mod.mention_notice_seconds() == 120

    async def test_while_off_an_untagged_message_records_nothing(self, frontend):
        """Not just "posts nothing": an install that does not want the bot speaking
        unprompted should not be paying per-thread memory for the feature either."""
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")

        await frontend._ingest_event(
            {
                "ts": "t2",
                "thread_ts": "t1",
                "text": "no tag here",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U_ALLOWED",
            }
        )

        assert not frontend._mention_notices
        frontend._app.client.chat_postMessage.assert_not_called()
        frontend._on_message.assert_not_awaited()

    async def test_switching_it_off_mid_flight_does_not_post(
        self, frontend, monkeypatch
    ):
        """The delay is read when the notice is scheduled and carried into the task,
        so a turned-off setting cannot be outlived by a task that posts anyway."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0.001)
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._mention_taggers[session_id] = {"U_ALLOWED"}
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "n.0"}

        await frontend._ingest_event(
            {
                "ts": "t2",
                "thread_ts": "t1",
                "text": "no tag here",
                "channel": "C1",
                "channel_type": "channel",
                "user": "U_ALLOWED",
            }
        )
        pending = frontend._mention_notices[session_id, "U_ALLOWED"]
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0)
        frontend._cancel_mention_notice(session_id, "U_ALLOWED")

        with pytest.raises(asyncio.CancelledError):
            await pending
        frontend._app.client.chat_postMessage.assert_not_called()


class TestMentionNotice:
    """A notice for each slip, and only for somebody who forgot the tag *and* left. While they
    are still typing they are still watching, and a notice read on arrival is one
    they never register."""

    def _event(self, ts: str, text: str = "and one more thing") -> dict:
        return {
            "ts": ts,
            "thread_ts": "t1",
            "text": text,
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }

    def _live_thread(self, frontend) -> int:
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        # A live thread is one somebody tagged into being.
        frontend._mention_taggers[session_id] = {"U_ALLOWED"}
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "n.0"}
        return session_id

    async def test_an_untagged_message_is_answered_after_the_wait(
        self, frontend, monkeypatch
    ):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0.001)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        # Held back, not posted inline.
        frontend._app.client.chat_postEphemeral.assert_not_called()
        await frontend._mention_notices[session_id, "U_ALLOWED"]

        sent = frontend._app.client.chat_postEphemeral.call_args[1]
        assert sent["user"] == "U_ALLOWED"  # only whoever forgot sees it
        assert sent["thread_ts"] == "t1"  # in the thread, not at channel root
        assert "<@U_SELF>" in sent["text"]  # and it names the tag to use
        # Cosmetic, not a ping: an ephemeral message cannot notify anyone.
        assert sent["text"].startswith("<@U_ALLOWED> ")
        # Never the public form: the whole point is that the thread stays clean.
        frontend._app.client.chat_postMessage.assert_not_called()
        frontend._on_message.assert_not_awaited()

    async def test_the_wait_is_the_configured_one(self, frontend, monkeypatch):
        slept: list[float] = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        monkeypatch.setattr(slack_mod.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 120.0)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        await frontend._mention_notices[session_id, "U_ALLOWED"]

        assert slept == [120.0]

    async def test_another_untagged_message_restarts_the_wait(
        self, frontend, monkeypatch
    ):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        first = frontend._mention_notices[session_id, "U_ALLOWED"]
        await asyncio.sleep(0)
        await frontend._ingest_event(self._event("t3", "hello?"))
        second = frontend._mention_notices[session_id, "U_ALLOWED"]

        assert second is not first
        with pytest.raises(asyncio.CancelledError):
            await first
        # The replaced task's cleanup must not take the reschedule down with it.
        assert frontend._mention_notices[session_id, "U_ALLOWED"] is second
        frontend._app.client.chat_postMessage.assert_not_called()

    async def test_a_tagged_message_cancels_it(self, frontend, monkeypatch):
        """They corrected themselves. Saying it anyway is the bot lecturing."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        pending = frontend._mention_notices[session_id, "U_ALLOWED"]
        await asyncio.sleep(0)
        await frontend._ingest_event(self._event("t3", "<@U_SELF> sorry, this"))

        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not frontend._mention_notices
        frontend._on_message.assert_awaited_once()

    async def test_it_is_said_every_time_they_forget(self, frontend, monkeypatch):
        """A reminder that stops after the first one leaves the next slip sitting
        unanswered in a thread the person thinks the bot is reading. The delay is
        what keeps this quiet: a burst of untagged messages still gets one."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0.001)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        await frontend._mention_notices[session_id, "U_ALLOWED"]
        await frontend._ingest_event(self._event("t3", "still forgetting"))
        await frontend._mention_notices[session_id, "U_ALLOWED"]

        assert frontend._app.client.chat_postEphemeral.call_count == 2

    async def test_a_later_slip_after_a_tag_is_said_again(self, frontend, monkeypatch):
        """Tagging correctly in between does not use the reminder up either."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0.001)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        await frontend._mention_notices[session_id, "U_ALLOWED"]
        await frontend._ingest_event(self._event("t3", "<@U_SELF> this one tagged"))
        await frontend._ingest_event(self._event("t4", "forgot again"))
        await frontend._mention_notices[session_id, "U_ALLOWED"]

        assert frontend._app.client.chat_postEphemeral.call_count == 2

    async def test_a_thread_the_bot_is_not_in_gets_nothing(self, frontend, monkeypatch):
        """Ordinary channel chatter. Answering it would make the bot talk in
        threads nobody invited it into.

        The notice is switched on deliberately: with it off this passes on the
        `delay <= 0` return and proves nothing about the session check."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)

        await frontend._ingest_event(self._event("t2"))

        assert not frontend._mention_notices
        frontend._app.client.chat_postEphemeral.assert_not_called()
        frontend._app.client.chat_postMessage.assert_not_called()

    async def test_an_evicted_thread_drops_its_notice(self, frontend, monkeypatch):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        pending = frontend._mention_notices[session_id, "U_ALLOWED"]
        frontend._forget_session(session_id)

        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not frontend._mention_notices

    async def test_stop_drops_it_too(self, frontend, monkeypatch):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        pending = frontend._mention_notices[session_id, "U_ALLOWED"]
        await frontend.stop()

        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not frontend._mention_notices

    async def test_a_failed_post_is_logged_not_raised(self, frontend, monkeypatch):
        """The notice is a courtesy. A Slack error here must not surface as a task
        exception on a thread that is otherwise working."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0.001)
        session_id = self._live_thread(frontend)
        frontend._app.client.chat_postEphemeral.side_effect = RuntimeError("nope")

        await frontend._ingest_event(self._event("t2"))
        await frontend._mention_notices[session_id, "U_ALLOWED"]

        frontend._app.client.chat_postEphemeral.assert_awaited_once()

    async def test_only_the_person_who_tagged_is_nudged(self, frontend, monkeypatch):
        """A thread the bot was pulled into still carries other conversations.
        Somebody answering their colleague did not forget a tag, so telling them
        to add one is the bot talking over a conversation it is not in."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        self._live_thread(frontend)
        frontend._pinned_allowed_user_ids = {"U_ALLOWED", "U_OTHER"}
        event = self._event("t2") | {"user": "U_OTHER"}

        await frontend._ingest_event(event)

        assert not frontend._mention_notices
        frontend._app.client.chat_postMessage.assert_not_called()
        frontend._on_message.assert_not_awaited()

    async def test_an_app_posting_into_the_thread_is_not_nudged(
        self, frontend, monkeypatch
    ):
        """The same guard covers a Slack app with a bot user: it posts with a
        `user` id and no `bot_message` subtype, so it reaches the tag gate like a
        human would. It has never tagged anyone, and it cannot read a nudge."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        self._live_thread(frontend)
        frontend._pinned_allowed_user_ids = {"U_ALLOWED", "U_APP"}
        event = self._event("t2") | {"user": "U_APP", "bot_id": "B_APP"}

        await frontend._ingest_event(event)

        assert not frontend._mention_notices
        frontend._app.client.chat_postMessage.assert_not_called()

    async def test_tagging_records_the_tagger(self, frontend, monkeypatch):
        """End to end: the tag that opens the thread is what later licenses the
        notice, so a real conversation needs no hand-placed state."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = _session_key("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "n.0"}

        await frontend._ingest_event(self._event("t1", "<@U_SELF> have a look"))
        assert frontend._mention_taggers[session_id] == {"U_ALLOWED"}

        await frontend._ingest_event(self._event("t2"))
        assert (session_id, "U_ALLOWED") in frontend._mention_notices
        frontend._cancel_mention_notice(session_id, "U_ALLOWED")

    async def test_the_notice_carries_a_button_for_this_thread(
        self, frontend, monkeypatch
    ):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0.001)
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))
        await frontend._mention_notices[session_id, "U_ALLOWED"]

        sent = frontend._app.client.chat_postEphemeral.call_args[1]
        section, actions = sent["blocks"]
        # Slack stops rendering `text` once blocks are present.
        assert section["text"]["text"] == sent["text"]
        button = actions["elements"][0]
        assert button["action_id"] == slack_mod.REPLAY_ACTION_ID
        assert slack_mod._parse_continue_value(button["value"]) == ("C1", "t1")

    async def test_untagged_messages_are_held_until_a_tag(self, frontend, monkeypatch):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._live_thread(frontend)
        key = (session_id, "U_ALLOWED")

        await frontend._ingest_event(self._event("t2", "first"))
        await frontend._ingest_event(self._event("t3", "second"))
        # A reconnect's catch-up hands the same message back.
        await frontend._ingest_event(self._event("t3", "second"))
        assert [e["ts"] for e in frontend._untagged_msgs[key]] == ["t2", "t3"]

        await frontend._ingest_event(self._event("t4", "<@U_SELF> tagged now"))
        assert key not in frontend._untagged_msgs

    async def test_the_held_backlog_is_capped(self, frontend, monkeypatch, caplog):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        monkeypatch.setattr(slack_mod, "GATED_MSG_BACKLOG_MAX", 2)
        session_id = self._live_thread(frontend)

        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            for ts in ("t2", "t3", "t4"):
                await frontend._ingest_event(self._event(ts))

        held = frontend._untagged_msgs[session_id, "U_ALLOWED"]
        assert [e["ts"] for e in held] == ["t3", "t4"]
        assert "dropped the oldest (t2)" in caplog.text
        frontend._cancel_mention_notice(session_id, "U_ALLOWED")

    async def test_a_disabled_notice_holds_nothing(self, frontend):
        session_id = self._live_thread(frontend)

        await frontend._ingest_event(self._event("t2"))

        assert not frontend._untagged_msgs
        assert session_id in frontend._sessions

    async def test_forgetting_the_thread_drops_the_held_messages(
        self, frontend, monkeypatch
    ):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._live_thread(frontend)
        frontend._untagged_msgs[_session_key("C9", "t9"), "U_ALLOWED"] = []

        await frontend._ingest_event(self._event("t2"))
        frontend._forget_session(session_id)

        assert list(frontend._untagged_msgs) == [
            (_session_key("C9", "t9"), "U_ALLOWED")
        ]

    async def test_forgetting_the_thread_drops_the_tagger(self, frontend):
        session_id = self._live_thread(frontend)

        frontend._forget_session(session_id)

        assert session_id not in frontend._mention_taggers


class TestMentionNoticePerPerson:
    """Two people can each be mid-conversation with the bot in one thread, and
    both can forget the tag. Neither the tagger set nor the once-only gate is
    allowed to let one of them stand in for the other."""

    def _event(self, ts: str, user: str, text: str = "and one more thing") -> dict:
        return {
            "ts": ts,
            "thread_ts": "t1",
            "text": text,
            "channel": "C1",
            "channel_type": "channel",
            "user": user,
        }

    def _two_taggers(self, frontend) -> int:
        frontend._pinned_allowed_user_ids = {"U_ALICE", "U_BOB"}
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "n.0"}
        return _session_key("C1", "t1")

    async def test_both_taggers_are_told_once_each(self, frontend, monkeypatch):
        """The flow this exists for: both tag, both forget, both hear about it."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0.001)
        session_id = self._two_taggers(frontend)

        await frontend._ingest_event(self._event("t1", "U_ALICE", "<@U_SELF> hi"))
        await frontend._ingest_event(self._event("t2", "U_BOB", "<@U_SELF> me too"))
        assert frontend._mention_taggers[session_id] == {"U_ALICE", "U_BOB"}

        await frontend._ingest_event(self._event("t3", "U_ALICE"))
        await frontend._mention_notices[session_id, "U_ALICE"]
        await frontend._ingest_event(self._event("t4", "U_BOB"))
        await frontend._mention_notices[session_id, "U_BOB"]

        told = [
            call[1]["user"]
            for call in frontend._app.client.chat_postEphemeral.call_args_list
        ]
        assert told == ["U_ALICE", "U_BOB"]

    async def test_each_is_told_on_every_slip(self, frontend, monkeypatch):
        """Alice being told again does not use up Bob's telling, and Bob still
        gets his own."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 0.001)
        session_id = self._two_taggers(frontend)
        await frontend._ingest_event(self._event("t1", "U_ALICE", "<@U_SELF> hi"))
        await frontend._ingest_event(self._event("t2", "U_BOB", "<@U_SELF> me too"))

        await frontend._ingest_event(self._event("t3", "U_ALICE"))
        await frontend._mention_notices[session_id, "U_ALICE"]
        await frontend._ingest_event(self._event("t4", "U_ALICE", "still nothing?"))
        await frontend._mention_notices[session_id, "U_ALICE"]
        await frontend._ingest_event(self._event("t5", "U_BOB"))
        await frontend._mention_notices[session_id, "U_BOB"]

        told = [
            call.kwargs["user"]
            for call in frontend._app.client.chat_postEphemeral.call_args_list
        ]
        assert told == ["U_ALICE", "U_ALICE", "U_BOB"]

    async def test_one_persons_tag_leaves_the_others_notice_pending(
        self, frontend, monkeypatch
    ):
        """A tagged message only clears the sender's own pending notice. Alice
        still forgot, and Bob getting it right does nothing about that."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._two_taggers(frontend)
        await frontend._ingest_event(self._event("t1", "U_ALICE", "<@U_SELF> hi"))
        await frontend._ingest_event(self._event("t2", "U_BOB", "<@U_SELF> me too"))

        await frontend._ingest_event(self._event("t3", "U_ALICE"))
        pending = frontend._mention_notices[session_id, "U_ALICE"]
        await frontend._ingest_event(self._event("t4", "U_BOB", "<@U_SELF> still here"))

        assert frontend._mention_notices[session_id, "U_ALICE"] is pending
        assert not pending.cancelled()
        frontend._cancel_mention_notice(session_id, "U_ALICE")

    async def test_a_persons_own_tag_clears_their_notice(self, frontend, monkeypatch):
        """The other half: they corrected themselves, so drop it."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._two_taggers(frontend)
        await frontend._ingest_event(self._event("t1", "U_ALICE", "<@U_SELF> hi"))

        await frontend._ingest_event(self._event("t2", "U_ALICE"))
        pending = frontend._mention_notices[session_id, "U_ALICE"]
        await frontend._ingest_event(self._event("t3", "U_ALICE", "<@U_SELF> sorry"))

        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not frontend._mention_notices

    async def test_evicting_the_thread_drops_every_pending_notice(
        self, frontend, monkeypatch
    ):
        """Eviction is the thread going away, not one person correcting himself,
        so it takes both."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = self._two_taggers(frontend)
        await frontend._ingest_event(self._event("t1", "U_ALICE", "<@U_SELF> hi"))
        await frontend._ingest_event(self._event("t2", "U_BOB", "<@U_SELF> me too"))
        await frontend._ingest_event(self._event("t3", "U_ALICE"))
        await frontend._ingest_event(self._event("t4", "U_BOB"))
        waiting = [
            frontend._mention_notices[session_id, "U_ALICE"],
            frontend._mention_notices[session_id, "U_BOB"],
        ]

        frontend._forget_session(session_id)

        for task in waiting:
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not frontend._mention_notices
        assert session_id not in frontend._mention_taggers


# ---------------------------------------------------------------------------
# Reply soft-limit gate
# ---------------------------------------------------------------------------


@pytest.fixture
def no_notice_delay(monkeypatch):
    """Post the gate notice as soon as its task is awaited."""
    monkeypatch.setattr(slack_mod, "reply_limit_notice_seconds", lambda: 0)


class TestReplySoftLimit:
    def _dm_event(self, ts: str, text: str) -> dict:
        return {
            "ts": ts,
            "text": text,
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }

    async def test_gates_inbound_when_over_limit(self, frontend, no_notice_delay):
        session_id = _session_key("D1", "200.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.chat_postEphemeral.return_value = {"ok": True}

        await frontend._ingest_event(self._dm_event("200.0", "another question"))

        frontend._on_message.assert_not_awaited()
        # The lock is not held back with the notice: the sender sees the message
        # was taken the moment it was gated, whatever the delay is set to.
        frontend._app.client.reactions_add.assert_awaited_once_with(
            channel="D1", timestamp="200.0", name=slack_mod.GATED_EMOJI
        )
        # Held back, not posted inline: `_ingest_event` returns before the notice
        # task has had a chance to run.
        frontend._app.client.chat_postEphemeral.assert_not_called()

        await frontend._gate_notices[session_id]

        kwargs = frontend._app.client.chat_postEphemeral.call_args.kwargs
        assert kwargs["channel"] == "D1"
        assert kwargs["user"] == "U_ALLOWED"
        assert kwargs["thread_ts"] == "200.0"
        assert CONTINUE_COMMAND in kwargs["text"]
        # Cosmetic here, exactly as in the mention notice: an ephemeral message
        # never enters channel history, so the mention cannot ping anybody.
        assert kwargs["text"].startswith("<@U_ALLOWED> ")
        # The note has to be in a block, not only in `text`: Slack stops
        # rendering `text` once blocks are present, so a card with just the
        # actions block showed a bare button that explained nothing.
        section = kwargs["blocks"][0]
        assert section["type"] == "section"
        assert section["text"]["text"] == kwargs["text"]
        buttons = [
            element
            for block in kwargs["blocks"]
            if block["type"] == "actions"
            for element in block["elements"]
        ]
        assert [b["action_id"] for b in buttons] == [slack_mod.CONTINUE_ACTION_ID]
        # The routing rides in the value: channel and the thread to resume.
        assert buttons[0]["value"] == "D1|200.0"
        assert session_id not in frontend._gate_notices

    async def test_the_notice_waits_the_configured_delay(self, frontend, monkeypatch):
        """The delay is what keeps the card out of the middle of a burst. A notice
        that lands between two messages is read on arrival, and the sender is
        still typing, so they never register that the thread stopped."""
        slept: list[float] = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        monkeypatch.setattr(slack_mod.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(slack_mod, "reply_limit_notice_seconds", lambda: 4.2)
        session_id = _session_key("D1", "204.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.chat_postEphemeral.return_value = {"ok": True}

        await frontend._ingest_event(self._dm_event("204.0", "hello?"))
        await frontend._gate_notices[session_id]

        assert slept == [4.2]

    async def test_a_second_gated_message_restarts_the_wait(
        self, frontend, monkeypatch
    ):
        """Debounce. A burst of messages means the sender is still typing, and a notice
        that lands mid-burst is read on arrival — the failure the delay exists to
        avoid. The wait has to fall after their *last* message, and they are still
        told only once."""
        monkeypatch.setattr(slack_mod, "reply_limit_notice_seconds", lambda: 3600)
        session_id = _session_key("D1", "205.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._app.client.chat_postEphemeral.return_value = {"ok": True}

        await frontend._ingest_event(self._dm_event("205.0", "one"))
        first = frontend._gate_notices[session_id]
        await asyncio.sleep(0)  # let it reach its sleep, so cancelling runs its finally
        await frontend._ingest_event(
            self._dm_event("205.1", "two") | {"thread_ts": "205.0"}
        )
        second = frontend._gate_notices[session_id]

        assert second is not first
        with pytest.raises(asyncio.CancelledError):
            await first
        # The replaced task's cleanup must not take the reschedule down with it.
        assert frontend._gate_notices[session_id] is second
        frontend._app.client.chat_postEphemeral.assert_not_called()

        monkeypatch.setattr(slack_mod, "reply_limit_notice_seconds", lambda: 0)
        await frontend._ingest_event(
            self._dm_event("205.2", "three") | {"thread_ts": "205.0"}
        )
        await frontend._gate_notices[session_id]
        assert frontend._app.client.chat_postEphemeral.call_count == 1
        assert session_id not in frontend._gate_deadlines

    async def test_the_debounce_cannot_defer_past_the_ceiling(
        self, frontend, monkeypatch
    ):
        """Otherwise somebody typing every three seconds never learns the thread is
        gated."""
        slept: list[float] = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        monkeypatch.setattr(slack_mod.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(slack_mod, "reply_limit_notice_seconds", lambda: 4.2)
        monkeypatch.setattr(slack_mod, "REPLY_LIMIT_NOTICE_MAX_HOLD", 0.0)
        session_id = _session_key("D1", "209.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.chat_postEphemeral.return_value = {"ok": True}

        await frontend._ingest_event(self._dm_event("209.0", "hello?"))
        await frontend._gate_notices[session_id]

        # Ceiling already spent, so the notice goes out now rather than in 4.2s.
        assert slept == [0.0]
        frontend._app.client.chat_postEphemeral.assert_called_once()

    async def test_continue_cancels_a_pending_notice(self, frontend):
        """Otherwise it arrives after the thread resumed and tells the user to send
        what they just sent."""
        session_id = _session_key("D1", "206.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()

        await frontend._ingest_event(self._dm_event("206.0", "hello?"))
        pending = frontend._gate_notices[session_id]
        await frontend._ingest_event(
            self._dm_event("206.1", CONTINUE_COMMAND) | {"thread_ts": "206.0"}
        )

        with pytest.raises(asyncio.CancelledError):
            await pending
        assert session_id not in frontend._gate_notices
        frontend._app.client.chat_postEphemeral.assert_not_called()
        # The lock comes off the gated message: the thread is open again, and a
        # lock left behind says the opposite.
        frontend._app.client.reactions_remove.assert_awaited_once_with(
            channel="D1", timestamp="206.0", name=slack_mod.GATED_EMOJI
        )
        # Typing the command is somebody asking to carry on, not asking for what
        # they missed. The backlog goes with the notice and is not replayed; the
        # button is the path that replays it.
        assert session_id not in frontend._gated_msgs
        frontend._on_message.assert_not_awaited()

    async def test_a_burst_keeps_the_backlog_and_moves_the_lock(
        self, frontend, no_notice_delay
    ):
        """One lock per session, on the newest gated message, because that is the
        one the notice is about. The earlier ones are kept: the card belongs to
        the thread, and one press has to recover everything the gate dropped."""
        session_id = _session_key("D1", "210.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._app.client.chat_postEphemeral.return_value = {"ok": True}

        await frontend._ingest_event(self._dm_event("210.0", "one"))
        await frontend._ingest_event(
            self._dm_event("210.1", "two") | {"thread_ts": "210.0"}
        )
        await frontend._gate_notices[session_id]

        assert frontend._app.client.reactions_add.await_args_list[-1].kwargs == {
            "channel": "D1",
            "timestamp": "210.1",
            "name": slack_mod.GATED_EMOJI,
        }
        frontend._app.client.reactions_remove.assert_awaited_once_with(
            channel="D1", timestamp="210.0", name=slack_mod.GATED_EMOJI
        )
        assert [e["ts"] for e in frontend._gated_msgs[session_id]] == ["210.0", "210.1"]
        assert [e["text"] for e in frontend._gated_msgs[session_id]] == ["one", "two"]

    async def test_the_same_message_is_held_once(self, frontend, no_notice_delay):
        """A gated message returns before the `_processed_ts` bookkeeping, so a
        re-delivery or a `_catchup` after a reconnect hands it back. One entry
        per message, or the button runs the same one twice."""
        session_id = _session_key("D1", "213.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._app.client.chat_postEphemeral.return_value = {"ok": True}

        for _ in range(2):
            await frontend._ingest_event(self._dm_event("213.0", "hello?"))

        assert [e["ts"] for e in frontend._gated_msgs[session_id]] == ["213.0"]

    async def test_the_backlog_is_capped(self, frontend, monkeypatch, caplog):
        """Otherwise a thread pins memory for as long as somebody keeps typing
        past the gate. Past the cap the oldest is dropped and never runs."""
        monkeypatch.setattr(slack_mod, "GATED_MSG_BACKLOG_MAX", 2)
        session_id = _session_key("D1", "212.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()

        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            for ts in ("212.0", "212.1", "212.2"):
                await frontend._ingest_event(
                    self._dm_event(ts, f"m{ts}") | {"thread_ts": "212.0"}
                )

        assert [e["ts"] for e in frontend._gated_msgs[session_id]] == ["212.1", "212.2"]
        assert "gated backlog over 2, dropped the oldest (212.0)" in caplog.text

    async def test_stop_cancels_pending_notices(self, frontend):
        session_id = _session_key("D1", "207.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()

        await frontend._ingest_event(self._dm_event("207.0", "hello?"))
        pending = frontend._gate_notices[session_id]
        await frontend.stop()

        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not frontend._gate_notices
        assert session_id not in frontend._gated_msgs
        # The entry goes, the reaction stays: a Slack call in teardown can hang
        # the loop, and a stale lock after a shutdown is already the accepted
        # shape here (a force-killed daemon leaves :eyes: behind the same way).
        frontend._app.client.reactions_remove.assert_not_awaited()

    async def test_forgetting_a_session_cancels_its_notice(self, frontend):
        session_id = _session_key("D1", "208.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()

        await frontend._ingest_event(self._dm_event("208.0", "hello?"))
        pending = frontend._gate_notices[session_id]
        frontend._forget_session(session_id)

        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not frontend._gate_notices
        assert session_id not in frontend._gated_msgs
        frontend._app.client.reactions_remove.assert_not_awaited()

    async def test_under_limit_processes_normally(self, frontend):
        session_id = _session_key("D1", "201.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT - 1

        await frontend._ingest_event(self._dm_event("201.0", "still going"))

        frontend._on_message.assert_awaited_once()

    async def test_continue_resets_and_processes_remainder(self, frontend):
        session_id = _session_key("D1", "202.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT

        await frontend._ingest_event(
            self._dm_event("202.0", f"{CONTINUE_COMMAND} now do X")
        )

        # Reset to zero, then charged again as the remainder becomes a turn.
        assert frontend._reply_counts[session_id] == 1
        frontend._on_message.assert_awaited_once()
        _, text = frontend._on_message.call_args[0]
        assert "now do X" in text
        assert CONTINUE_COMMAND not in text

    async def test_bare_continue_resets_and_drops(self, frontend):
        session_id = _session_key("D1", "203.0")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT

        await frontend._ingest_event(self._dm_event("203.0", CONTINUE_COMMAND))

        assert frontend._reply_counts[session_id] == 0
        frontend._on_message.assert_not_awaited()

    async def test_a_queued_message_is_counted_before_it_runs(
        self, frontend, monkeypatch
    ):
        """The count is kept where a message becomes a turn, not where its reply
        posts. Kept at the reply, a message already running and a second one
        queued behind it both saw a count of zero, and the thread went over
        budget without the gate ever firing."""
        monkeypatch.setattr(slack_mod, "reply_soft_limit", lambda: 1)
        session_id = _session_key("D1", "211.0")
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()

        await frontend._ingest_event(self._dm_event("211.0", "one"))
        # No reply has posted for the first turn yet. That is the point.
        await frontend._ingest_event(
            self._dm_event("211.1", "two") | {"thread_ts": "211.0"}
        )

        assert frontend._on_message.await_count == 1
        assert [e["ts"] for e in frontend._gated_msgs[session_id]] == ["211.1"]

    async def test_a_suggestion_tap_pays_the_budget(self, frontend):
        """A tap is a turn like a typed message, so it must not be a way to run
        past the limit."""
        session_id = _session_key("C1", "t1")
        frontend._app.client.reactions_add = AsyncMock()

        await frontend._on_suggestion_action(
            {
                "user": {"id": "U_ALLOWED", "name": "testuser"},
                "channel": {"id": "C1"},
                "message": {"ts": "300.0", "thread_ts": "t1"},
                "actions": [{"text": {"text": "Do the thing"}}],
            }
        )

        assert frontend._reply_counts[session_id] == 1

    async def test_a_suggestion_tap_writes_an_inbound_log_line(self, frontend, caplog):
        """A tap leaves no Slack message, so this line is the only record that it
        happened at all."""
        frontend._app.client.reactions_add = AsyncMock()

        with caplog.at_level(logging.INFO, logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(
                {
                    "user": {"id": "U_ALLOWED", "name": "testuser"},
                    "channel": {"id": "C1"},
                    "message": {"ts": "300.0", "thread_ts": "t1"},
                    "actions": [{"text": {"text": "Do the thing"}}],
                }
            )

        lines = [r.getMessage() for r in caplog.records]
        inbound = [ln for ln in lines if ln.startswith("slack C1/t1: ")]
        assert inbound, f"no inbound line for the tap; got {lines}"
        line = inbound[0]
        # The same shape a typed message writes, so one grep finds both...
        assert "U_ALLOWED" in line
        assert "Do the thing" in line
        # ...and a marker, so a reader never goes looking for a Slack message
        # that a tap does not leave behind.
        assert line.endswith("(button)"), line

    async def test_a_tap_log_line_names_the_menu_it_answered(self, frontend, caplog):
        """The prefix names the thread, which can hold many menus; the line
        also names the menu message the tap answered."""
        frontend._app.client.reactions_add = AsyncMock()

        with caplog.at_level(logging.INFO, logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(
                {
                    "user": {"id": "U_ALLOWED", "name": "testuser"},
                    "channel": {"id": "C1"},
                    "message": {"ts": "300.0", "thread_ts": "t1"},
                    "actions": [{"text": {"text": "Do the thing"}}],
                }
            )

        lines = [r.getMessage() for r in caplog.records]
        inbound = [ln for ln in lines if ln.startswith("slack C1/t1: ")]
        assert inbound, f"no inbound line for the tap; got {lines}"
        assert "[menu-ts: 300.0] Do the thing (button)" in inbound[0]

    async def test_a_tap_without_a_message_logs_no_menu_ts(self, frontend, caplog):
        """No message in the payload means no menu to name: the field is left
        out rather than printed empty."""
        frontend._app.client.reactions_add = AsyncMock()

        with caplog.at_level(logging.INFO, logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(
                {
                    "user": {"id": "U_ALLOWED", "name": "testuser"},
                    "channel": {"id": "C1"},
                    "actions": [{"text": {"text": "Do the thing"}}],
                }
            )

        lines = [r.getMessage() for r in caplog.records if "(button)" in r.getMessage()]
        assert lines, "no inbound line for the tap"
        assert "menu-ts" not in lines[0]
        assert lines[0].endswith('"testuser"] Do the thing (button)'), lines[0]

    async def test_a_dropped_tap_writes_no_inbound_line(self, frontend, caplog):
        """Logged at dispatch, not on arrival: a tap from someone who may not
        send never reached the agent, so it must not read as an inbound
        message."""
        frontend._app.client.reactions_add = AsyncMock()

        with caplog.at_level(logging.INFO, logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(
                {
                    "user": {"id": "U_NOT_ALLOWED", "name": "stranger"},
                    "channel": {"id": "C1"},
                    "message": {"ts": "300.0", "thread_ts": "t1"},
                    "actions": [{"text": {"text": "Do the thing"}}],
                }
            )

        assert not [r for r in caplog.records if r.getMessage().endswith("(button)")]


# ---------------------------------------------------------------------------
# Session eviction (memory bound)
# ---------------------------------------------------------------------------


class TestSessionEviction:
    def _dm_event(self, ts: str, thread_ts: str | None = None) -> dict:
        event = {
            "ts": ts,
            "text": "hi",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        if thread_ts is not None:
            event["thread_ts"] = thread_ts
        return event

    async def test_evicts_oldest_over_cap(self, frontend):
        with patch("claude_on_the_fly.slack.session_cap", lambda: 2):
            for ts in ("300.0", "301.0", "302.0"):
                await frontend._ingest_event(self._dm_event(ts))

        assert len(frontend._sessions) == 2
        oldest = _session_key("D1", "300.0")
        assert oldest not in frontend._sessions
        assert oldest not in frontend._sender_names
        assert oldest not in frontend._workspace_names
        assert oldest not in frontend._channel_contexts
        assert oldest not in frontend._session_sender_ids
        assert oldest not in frontend._reply_counts

    async def test_recent_activity_protects_session(self, frontend):
        with patch("claude_on_the_fly.slack.session_cap", lambda: 2):
            await frontend._ingest_event(self._dm_event("400.0"))
            await frontend._ingest_event(self._dm_event("401.0"))
            # Touch the first thread again with a reply, moving it to the back.
            await frontend._ingest_event(self._dm_event("400.1", thread_ts="400.0"))
            # A new thread now evicts 401 (the oldest), not the touched 400.
            await frontend._ingest_event(self._dm_event("402.0"))

        assert _session_key("D1", "400.0") in frontend._sessions
        assert _session_key("D1", "401.0") not in frontend._sessions

    async def test_forget_session_clears_all_dicts(self, frontend):
        session_id = 12345
        frontend._sessions[session_id] = ("D1", "t")
        frontend._sender_names[session_id] = "hoss"
        frontend._reply_counts[session_id] = 5
        frontend._in_flight[session_id] = ("D1", "t")

        frontend._forget_session(session_id)

        assert session_id not in frontend._sessions
        assert session_id not in frontend._sender_names
        assert session_id not in frontend._reply_counts
        assert session_id not in frontend._in_flight


# ---------------------------------------------------------------------------
# Slash commands + skill picker (bot token only)
# ---------------------------------------------------------------------------


@pytest.fixture
def bot_frontend():
    with patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls:
        mock_app = MagicMock()
        mock_app.client = MagicMock()
        mock_app.client.users_info = AsyncMock(
            return_value={"user": {"name": "testuser"}}
        )
        mock_app.client.conversations_info = AsyncMock(
            return_value={
                "channel": {"name": "general", "is_mpim": False, "is_private": False}
            }
        )
        mock_app.client.conversations_members = AsyncMock()
        mock_app.client.views_open = AsyncMock()
        mock_app.client.chat_postMessage = AsyncMock(
            return_value={"ok": True, "ts": "111.222"}
        )
        mock_app_cls.return_value = mock_app

        fe = SlackFrontend("xapp-tok", "xoxb-tok", "U_SELF", allowed_user_ids={"*"})
        fe._on_message = AsyncMock()
        yield fe


class TestAppInteractionRegistration:
    """The picker and shortcut are app-scoped so they always register; the slash
    command is workspace-global and therefore opt-in."""

    def test_registers_the_command_when_set(self, bot_frontend):
        with patch("claude_on_the_fly.slack.slash_command", lambda: "/cof-hoss"):
            bot_frontend._register_app_interactions()
        bot_frontend._app.command.assert_called_once_with("/cof-hoss")

    def test_skips_the_command_when_unset(self, bot_frontend):
        with patch("claude_on_the_fly.slack.slash_command", lambda: None):
            bot_frontend._register_app_interactions()
        bot_frontend._app.command.assert_not_called()

    @pytest.mark.parametrize("command", ["/cof-hoss", None])
    def test_picker_and_shortcut_register_either_way(self, bot_frontend, command):
        with patch("claude_on_the_fly.slack.slash_command", lambda: command):
            bot_frontend._register_app_interactions()
        bot_frontend._app.view.assert_called_once_with("cof_picker")
        bot_frontend._app.shortcut.assert_called_once_with("cof_run_skill")


class TestSlashCommandRouting:
    async def test_forwards_skill_verbatim(self, bot_frontend):
        ack, respond = AsyncMock(), AsyncMock()
        command = {
            "text": "simplify make it lean",
            "channel_id": "D1",
            "user_id": "U_A",
        }
        await bot_frontend._handle_slash_command(
            ack, command, {"trigger_id": "t"}, respond
        )

        ack.assert_awaited()
        # A real anchor message is posted and the run is threaded under it.
        bot_frontend._app.client.chat_postMessage.assert_awaited_once()
        bot_frontend._on_message.assert_awaited_once()
        session_id, prompt = bot_frontend._on_message.await_args.args
        assert prompt == "/simplify make it lean"
        assert session_id == _session_key("D1", "111.222")
        # No message asked for this run, so its start must not take the
        # reaction (or the reply-suppression flag) of one that did.
        assert bot_frontend._on_message.await_args.kwargs == {"unmarked": True}

    async def test_bare_command_opens_picker(self, bot_frontend):
        ack, respond = AsyncMock(), AsyncMock()
        with (
            patch("claude_on_the_fly.slack.cached_skills", AsyncMock(return_value=[])),
            patch("claude_on_the_fly.slack.get_backend", MagicMock()),
        ):
            await bot_frontend._handle_slash_command(
                ack,
                {"text": "", "channel_id": "D1", "user_id": "U"},
                {"trigger_id": "trig"},
                respond,
            )
        bot_frontend._app.client.views_open.assert_awaited_once()
        kwargs = bot_frontend._app.client.views_open.await_args.kwargs
        assert kwargs["trigger_id"] == "trig"
        assert kwargs["view"]["callback_id"] == "cof_picker"
        bot_frontend._on_message.assert_not_awaited()


class TestSkillPicker:
    def test_option_groups_grouped_by_plugin(self):
        from claude_on_the_fly.slack import _skill_option_groups

        groups = _skill_option_groups(
            [("gf-qa:foo", "desc foo"), ("gf-qa:bar", ""), ("babysit", "triage")]
        )
        assert [g["label"]["text"] for g in groups] == ["gf-qa", "user"]  # sorted
        gfqa = {o["value"]: o for o in groups[0]["options"]}
        assert gfqa["gf-qa:foo"]["text"]["text"] == "foo"  # short name shown
        assert gfqa["gf-qa:foo"]["description"]["text"] == "desc foo"
        assert "description" not in gfqa["gf-qa:bar"]  # omitted when empty
        assert groups[1]["options"][0]["value"] == "babysit"  # plain -> "user"

    def test_option_groups_empty(self):
        from claude_on_the_fly.slack import _skill_option_groups

        assert _skill_option_groups([]) == []

    def test_long_description_truncated_to_one_line(self):
        from claude_on_the_fly.slack import SKILL_DESC_MAXLEN, _skill_option_groups

        long = "word " * 40  # ~200 chars, multi-word
        groups = _skill_option_groups([("plug:x", long)])
        text = groups[0]["options"][0]["description"]["text"]
        assert len(text) <= SKILL_DESC_MAXLEN + 1  # + the ellipsis
        assert text.endswith("…")
        assert "\n" not in text

    async def test_open_picker_builds_static_select(self, bot_frontend):
        skills = AsyncMock(return_value=[("gf-qa:foo", "d"), ("babysit", "")])
        with (
            patch("claude_on_the_fly.slack.cached_skills", skills),
            patch("claude_on_the_fly.slack.get_backend", MagicMock()),
        ):
            await bot_frontend._open_skill_picker("trig", "D1", "U", "5.0")
        view = bot_frontend._app.client.views_open.await_args.kwargs["view"]
        element = view["blocks"][0]["element"]
        assert element["type"] == "static_select"
        assert element["action_id"] == "cof_skill"
        assert {g["label"]["text"] for g in element["option_groups"]} == {
            "gf-qa",
            "user",
        }
        assert view["private_metadata"] == "D1:U:5.0"

    async def test_open_picker_empty_skills_drops_select(self, bot_frontend):
        with (
            patch("claude_on_the_fly.slack.cached_skills", AsyncMock(return_value=[])),
            patch("claude_on_the_fly.slack.get_backend", MagicMock()),
        ):
            await bot_frontend._open_skill_picker("trig", "D1", "U", None)
        view = bot_frontend._app.client.views_open.await_args.kwargs["view"]
        assert view["blocks"][0]["type"] == "section"  # message, no select


class TestPickerSubmit:
    async def test_forwards_selected_skill_with_args(self, bot_frontend):
        ack = AsyncMock()
        view = {
            "private_metadata": "D1:U_A",
            "state": {
                "values": {
                    "skill": {"cof_skill": {"selected_option": {"value": "simplify"}}},
                    "args": {"cof_args": {"value": "trim it"}},
                }
            },
        }
        await bot_frontend._handle_picker_submit(ack, view)
        ack.assert_awaited()
        # No thread in metadata (bare picker) -> anchors to a posted message.
        bot_frontend._app.client.chat_postMessage.assert_awaited_once()
        bot_frontend._on_message.assert_awaited_once()
        session_id, prompt = bot_frontend._on_message.await_args.args
        assert prompt == "/simplify trim it"
        assert session_id == _session_key("D1", "111.222")

    async def test_no_selection_is_noop(self, bot_frontend):
        ack = AsyncMock()
        view = {"private_metadata": "D1:U", "state": {"values": {}}}
        await bot_frontend._handle_picker_submit(ack, view)
        bot_frontend._on_message.assert_not_awaited()


class TestStartGatesOnToken:
    async def test_bot_token_registers_commands(self, bot_frontend):
        bot_frontend._register_app_interactions = MagicMock()
        with (
            patch("claude_on_the_fly.slack.AsyncSocketModeHandler") as handler_cls,
            patch("claude_on_the_fly.slack.get_backend", MagicMock()),
            patch("claude_on_the_fly.slack.cached_skills", AsyncMock(return_value=[])),
        ):
            handler_cls.return_value.start_async = AsyncMock()
            await bot_frontend.start(AsyncMock())
        bot_frontend._register_app_interactions.assert_called_once()
        if bot_frontend._warm_task:
            await bot_frontend._warm_task

    async def test_a_socket_hello_runs_catch_up(self, frontend):
        """Socket Mode's `hello` is a connection frame, not an Events API event,
        so Bolt never dispatches it to `app.event("hello")`. Catch-up hung off
        that registration and never ran, on a start or on a reconnect."""
        frontend._on_hello = AsyncMock()
        with patch("claude_on_the_fly.slack.AsyncSocketModeHandler") as handler_cls:
            handler_cls.return_value.start_async = AsyncMock()
            client = handler_cls.return_value.client
            client.message_listeners = []
            await frontend.start(AsyncMock())

        assert len(client.message_listeners) == 1
        listener = client.message_listeners[0]
        await listener(client, {"type": "events_api", "envelope_id": "e1"}, "")
        assert frontend._hello_task is None
        await listener(client, {"type": "hello"}, "")
        await frontend._hello_task
        frontend._on_hello.assert_awaited_once()

    async def test_user_token_skips_commands(self, frontend):
        frontend._register_app_interactions = MagicMock()
        with patch("claude_on_the_fly.slack.AsyncSocketModeHandler") as handler_cls:
            handler_cls.return_value.start_async = AsyncMock()
            await frontend.start(AsyncMock())
        frontend._register_app_interactions.assert_not_called()
        assert frontend._warm_task is None

    async def test_user_token_still_registers_suggestion_handler(self, frontend):
        """Buttons render on every reply and block_actions payloads reach a
        user-token install too, so the suggestion handler must be registered
        regardless of token kind (a tap was previously a 404). The gate notice's
        Continue button rides the same rule: it lives on an ephemeral message,
        which both installs receive."""
        frontend._on_suggestion_action = AsyncMock()
        frontend._on_continue_action = AsyncMock()
        frontend._on_replay_action = AsyncMock()
        frontend._on_approval_action = AsyncMock()
        frontend._on_bot_card_action = AsyncMock()
        with patch("claude_on_the_fly.slack.AsyncSocketModeHandler") as handler_cls:
            handler_cls.return_value.start_async = AsyncMock()
            await frontend.start(AsyncMock())
        patterns = [
            call.args[0].pattern for call in frontend._app.action.call_args_list
        ]
        assert r"^cotf-sugg:" in patterns
        assert r"^cotf-continue$" in patterns
        assert r"^cotf-replay$" in patterns
        # The approval card rides the same rule.
        assert r"^cotf-(grant|deny)$" in patterns
        # So does the first-contact card for an unlisted bot.
        assert r"^cotf-bot-(allow|ignore)$" in patterns
        action_cbs = [
            call.args[0]
            for call in frontend._app.action.return_value.call_args_list
            if not isinstance(call.args[0], MagicMock)
        ]
        assert len(action_cbs) == 5
        ack = AsyncMock()
        await action_cbs[0](ack, {"user": {"id": "U_ALLOWED"}})
        assert ack.await_count == 1
        frontend._on_suggestion_action.assert_awaited_once()
        await action_cbs[1](ack, {"user": {"id": "U_ALLOWED"}})
        assert ack.await_count == 2
        frontend._on_continue_action.assert_awaited_once()
        await action_cbs[2](ack, {"user": {"id": "U_ALLOWED"}})
        assert ack.await_count == 3
        frontend._on_replay_action.assert_awaited_once()
        await action_cbs[3](ack, {"user": {"id": "U_ALLOWED"}})
        assert ack.await_count == 4
        frontend._on_approval_action.assert_awaited_once()
        await action_cbs[4](ack, {"user": {"id": "U_ALLOWED"}})
        assert ack.await_count == 5
        frontend._on_bot_card_action.assert_awaited_once()


# ---------------------------------------------------------------------------
# $stop text prefix (works in threads; both token kinds)
# ---------------------------------------------------------------------------


class TestStopPrefix:
    async def test_aborts_and_does_not_forward(self, frontend):
        orch = MagicMock()
        orch.abort = AsyncMock(return_value=True)
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$stop",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        orch.abort.assert_awaited_once_with(_session_key("D1", "9.0"))
        frontend._on_message.assert_not_awaited()
        frontend._app.client.chat_postMessage.assert_awaited()

    async def test_targets_thread_session(self, frontend):
        orch = MagicMock()
        orch.abort = AsyncMock(return_value=False)
        frontend._orchestrator = orch
        event = {
            "ts": "9.9",
            "thread_ts": "5.0",
            "text": "$stop",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        orch.abort.assert_awaited_once_with(_session_key("D1", "5.0"))
        frontend._on_message.assert_not_awaited()


class TestCompactPrefix:
    async def test_queues_a_compaction_instead_of_a_reply(self, frontend):
        """It goes through the queue so it inherits the reaction and the live
        status a reply gets. A large thread takes minutes to compact, and silence
        is indistinguishable from a hung daemon."""
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$compact",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        orch.on_compact.assert_awaited_once_with(_session_key("D1", "9.0"))
        frontend._on_message.assert_not_awaited()

    async def test_targets_the_threads_own_session(self, frontend):
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch
        event = {
            "ts": "9.9",
            "thread_ts": "5.0",
            "text": "$compact",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        orch.on_compact.assert_awaited_once_with(_session_key("D1", "5.0"))

    async def test_records_catchup_bookkeeping(self, frontend):
        """The branch returns before the normal path does this, so a reconnect
        would otherwise re-ingest the trigger and compact a second time."""
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$compact",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        assert "D1:9.0" in frontend._processed_ts
        assert frontend._active_channels["D1"] == "9.0"

    async def test_works_when_the_thread_is_over_its_reply_budget(self, frontend):
        """Checked ahead of the soft-limit gate: a thread that has hit the cap is
        exactly the one that most needs compacting."""
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch
        session = _session_key("D1", "9.0")
        frontend._reply_counts[session] = 10_000
        event = {
            "ts": "9.0",
            "text": "$compact",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        orch.on_compact.assert_awaited_once()

    async def test_says_so_when_no_orchestrator_is_attached(self, frontend):
        frontend._orchestrator = None
        event = {
            "ts": "9.0",
            "text": "$compact",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        frontend._app.client.chat_postMessage.assert_awaited()
        frontend._on_message.assert_not_awaited()

    async def test_trailing_text_is_an_ordinary_message(self, frontend):
        """Exact match only, like $stop. "$compact the notes" is a request about
        notes, not a compaction."""
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$compact the meeting notes",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)
        orch.on_compact.assert_not_awaited()
        frontend._on_message.assert_awaited_once()


# ---------------------------------------------------------------------------
# $model text prefix
# ---------------------------------------------------------------------------


class TestModelPrefix:
    """The Slack half of the model command. The grammar is tested elsewhere;
    what matters here is that the words reach the orchestrator and that the
    command is never also sent to the agent as a prompt."""

    async def test_posts_what_the_orchestrator_answers(self, frontend):
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="Model: opus. Effort: high.")
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$model opus high",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)

        orch.on_model.assert_called_once_with(
            _session_key("D1", "9.0"), ["opus", "high"]
        )
        frontend._on_message.assert_not_awaited()
        posted = frontend._app.client.chat_postMessage.await_args.kwargs["text"]
        assert posted == "Model: opus. Effort: high."

    async def test_a_bare_command_asks_for_the_report(self, frontend):
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="Model: sonnet. Effort: unset.")
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$model",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)

        orch.on_model.assert_called_once_with(_session_key("D1", "9.0"), [])
        frontend._on_message.assert_not_awaited()

    async def test_targets_the_threads_own_session(self, frontend):
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="ok")
        frontend._orchestrator = orch
        event = {
            "ts": "9.9",
            "thread_ts": "5.0",
            "text": "$model opus",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)

        orch.on_model.assert_called_once_with(_session_key("D1", "5.0"), ["opus"])

    async def test_a_refusal_still_does_not_reach_the_agent(self, frontend):
        orch = MagicMock()
        orch.on_model = MagicMock(
            return_value="I do not know the model `sonet`. Try:\n- `opus`"
        )
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$model sonet",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)

        frontend._on_message.assert_not_awaited()
        frontend._app.client.chat_postMessage.assert_awaited()

    async def test_a_prefix_of_a_longer_word_is_an_ordinary_message(self, frontend):
        """`$model2` and `$models` are not this command. Matched on the whole
        first word, so a message that merely starts with the same letters is
        still answered."""
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="ok")
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$models are expensive",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)

        orch.on_model.assert_not_called()
        frontend._on_message.assert_awaited_once()

    async def test_without_an_orchestrator_it_says_so(self, frontend):
        frontend._orchestrator = None
        event = {
            "ts": "9.0",
            "text": "$model opus",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)

        frontend._on_message.assert_not_awaited()
        frontend._app.client.chat_postMessage.assert_awaited()

    async def test_the_command_is_marked_processed(self, frontend):
        """A reconnect re-fetches the thread, so an unmarked command would run
        twice."""
        orch = MagicMock()
        orch.on_model = MagicMock(return_value="ok")
        frontend._orchestrator = orch
        event = {
            "ts": "9.0",
            "text": "$model opus",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }
        await frontend._ingest_event(event)

        assert "D1:9.0" in frontend._processed_ts
        assert frontend._active_channels["D1"] == "9.0"


# ---------------------------------------------------------------------------
# Message shortcut (thread-aware picker)
# ---------------------------------------------------------------------------


class TestRunSkillShortcut:
    async def test_opens_thread_scoped_picker(self, bot_frontend):
        ack = AsyncMock()
        shortcut = {
            "trigger_id": "trig",
            "channel": {"id": "D1"},
            "user": {"id": "U_A"},
            "message": {"ts": "1.0", "thread_ts": "5.0"},
        }
        with (
            patch("claude_on_the_fly.slack.cached_skills", AsyncMock(return_value=[])),
            patch("claude_on_the_fly.slack.get_backend", MagicMock()),
        ):
            await bot_frontend._handle_run_skill_shortcut(ack, shortcut)
        ack.assert_awaited()
        assert bot_frontend._app.client.views_open.await_args is not None
        view = bot_frontend._app.client.views_open.await_args.kwargs["view"]
        assert view["private_metadata"] == "D1:U_A:5.0"

    async def test_root_message_uses_its_ts(self, bot_frontend):
        ack = AsyncMock()
        shortcut = {
            "trigger_id": "t",
            "channel": {"id": "D1"},
            "user": {"id": "U"},
            "message": {"ts": "1.0"},
        }
        with (
            patch("claude_on_the_fly.slack.cached_skills", AsyncMock(return_value=[])),
            patch("claude_on_the_fly.slack.get_backend", MagicMock()),
        ):
            await bot_frontend._handle_run_skill_shortcut(ack, shortcut)
        assert bot_frontend._app.client.views_open.await_args is not None
        view = bot_frontend._app.client.views_open.await_args.kwargs["view"]
        assert view["private_metadata"] == "D1:U:1.0"

    async def test_picker_submit_forwards_into_thread(self, bot_frontend):
        ack = AsyncMock()
        view = {
            "private_metadata": "D1:U_A:5.0",
            "state": {
                "values": {
                    "skill": {"cof_skill": {"selected_option": {"value": "simplify"}}},
                    "args": {"cof_args": {"value": ""}},
                }
            },
        }
        await bot_frontend._handle_picker_submit(ack, view)
        assert bot_frontend._on_message.await_args.kwargs == {"unmarked": True}
        # Thread already known (message shortcut) -> reuse it, no anchor post.
        bot_frontend._app.client.chat_postMessage.assert_not_awaited()
        bot_frontend._on_message.assert_awaited_once()
        session_id, prompt = bot_frontend._on_message.await_args.args
        assert prompt == "/simplify"
        assert session_id == _session_key("D1", "5.0")


# ---------------------------------------------------------------------------
# Bot-only progress indicator (assistant.threads.setStatus)
# ---------------------------------------------------------------------------


class TestStatusIndicator:
    async def test_bot_sets_status_when_thread_present(self, bot_frontend):
        sid = _session_key("D1", "5.0")
        bot_frontend._sessions[sid] = ("D1", "5.0")
        bot_frontend._app.client.assistant_threads_setStatus = AsyncMock()
        await bot_frontend._set_status(sid, "is thinking...")
        bot_frontend._app.client.assistant_threads_setStatus.assert_awaited_once_with(
            channel_id="D1", thread_ts="5.0", status="is thinking..."
        )

    async def test_user_token_skips_status(self, frontend):
        sid = _session_key("D1", "5.0")
        frontend._sessions[sid] = ("D1", "5.0")
        frontend._app.client.assistant_threads_setStatus = AsyncMock()
        await frontend._set_status(sid, "is thinking...")
        frontend._app.client.assistant_threads_setStatus.assert_not_awaited()

    async def test_no_thread_skips_status(self, bot_frontend):
        sid = _session_key("D1", None)
        bot_frontend._sessions[sid] = ("D1", None)
        bot_frontend._app.client.assistant_threads_setStatus = AsyncMock()
        await bot_frontend._set_status(sid, "is thinking...")
        bot_frontend._app.client.assistant_threads_setStatus.assert_not_awaited()

    async def test_status_failure_is_swallowed(self, bot_frontend):
        sid = _session_key("D1", "5.0")
        bot_frontend._sessions[sid] = ("D1", "5.0")
        bot_frontend._app.client.assistant_threads_setStatus = AsyncMock(
            side_effect=Exception("not an assistant thread")
        )
        # Must not raise — degrades to the emoji reaction already shown.
        await bot_frontend._set_status(sid, "is thinking...")

    async def test_send_typing_updates_live_status(self, bot_frontend):
        sid = _session_key("D1", "5.0")
        bot_frontend._sessions[sid] = ("D1", "5.0")
        bot_frontend._status_started[sid] = time.monotonic() - 12
        bot_frontend._status_verbs[sid] = ["percolating"]
        bot_frontend._app.client.assistant_threads_setStatus = AsyncMock()
        await bot_frontend.send_typing(sid)
        call = bot_frontend._app.client.assistant_threads_setStatus.await_args
        assert call is not None
        status = call.kwargs["status"]
        assert status.startswith("is ") and status.endswith("s)")

    async def test_verb_rotates_through_the_fixed_sequence(self, bot_frontend):
        # The order is shuffled once at notify_start; ticks walk that fixed
        # sequence by elapsed time — no per-tick random draw.
        sid = _session_key("D1", "5.0")
        bot_frontend._sessions[sid] = ("D1", "5.0")
        bot_frontend._status_verbs[sid] = ["alpha", "beta", "gamma"]
        set_status = AsyncMock()
        bot_frontend._app.client.assistant_threads_setStatus = set_status

        bot_frontend._status_started[sid] = time.monotonic()  # elapsed ~0 -> idx 0
        await bot_frontend.send_typing(sid)
        bot_frontend._status_started[sid] = time.monotonic() - 6  # ~6s -> idx 1
        await bot_frontend.send_typing(sid)

        statuses = [c.kwargs["status"] for c in set_status.await_args_list]
        assert statuses[0].startswith("is alpha… (")
        assert statuses[1].startswith("is beta… (")

    async def test_send_typing_noop_without_active_turn(self, bot_frontend):
        sid = _session_key("D1", "5.0")
        bot_frontend._sessions[sid] = ("D1", "5.0")
        bot_frontend._app.client.assistant_threads_setStatus = AsyncMock()
        await bot_frontend.send_typing(sid)
        bot_frontend._app.client.assistant_threads_setStatus.assert_not_awaited()

    async def test_notify_start_sets_status_without_pending_reaction(
        self, bot_frontend
    ):
        # Slash/picker forwards have a session route but no _pending_msg entry;
        # the status must still fire (regression: it used to sit behind the
        # pending-msg early return).
        sid = _session_key("D1", "5.0")
        bot_frontend._sessions[sid] = ("D1", "5.0")
        bot_frontend._app.client.assistant_threads_setStatus = AsyncMock()
        await bot_frontend.notify_start(sid)
        bot_frontend._app.client.assistant_threads_setStatus.assert_awaited_once()
        assert sid in bot_frontend._status_started


# ---------------------------------------------------------------------------
# Allowlist enforced on every command/shortcut/picker path
# ---------------------------------------------------------------------------


class TestAllowlistGate:
    async def test_slash_command_denied_for_unlisted_user(self, bot_frontend):
        bot_frontend._pinned_allowed_user_ids = {"U_OK"}
        ack, respond = AsyncMock(), AsyncMock()
        command = {"text": "simplify", "channel_id": "D1", "user_id": "U_BAD"}
        await bot_frontend._handle_slash_command(
            ack, command, {"trigger_id": "t"}, respond
        )
        respond.assert_awaited_with("Not authorized.")
        bot_frontend._on_message.assert_not_awaited()

    async def test_blocked_sender_denied_even_with_wildcard(self, bot_frontend):
        # bot_frontend allows "*"; a blocked id must still be refused.
        bot_frontend._pinned_blocked_senders = {"U_BAD"}
        ack, respond = AsyncMock(), AsyncMock()
        command = {"text": "simplify", "channel_id": "D1", "user_id": "U_BAD"}
        await bot_frontend._handle_slash_command(
            ack, command, {"trigger_id": "t"}, respond
        )
        respond.assert_awaited_with("Not authorized.")
        bot_frontend._on_message.assert_not_awaited()

    async def test_shortcut_denied_for_unlisted_user(self, bot_frontend):
        bot_frontend._pinned_allowed_user_ids = {"U_OK"}
        ack = AsyncMock()
        shortcut = {
            "trigger_id": "t",
            "channel": {"id": "D1"},
            "user": {"id": "U_BAD"},
            "message": {"ts": "1.0"},
        }
        await bot_frontend._handle_run_skill_shortcut(ack, shortcut)
        bot_frontend._app.client.views_open.assert_not_awaited()

    async def test_picker_submit_denied_for_unlisted_user(self, bot_frontend):
        bot_frontend._pinned_allowed_user_ids = {"U_OK"}
        ack = AsyncMock()
        view = {
            "private_metadata": "D1:U_BAD:",
            "state": {
                "values": {
                    "skill": {"cof_skill": {"selected_option": {"value": "simplify"}}},
                    "args": {"cof_args": {"value": ""}},
                }
            },
        }
        await bot_frontend._handle_picker_submit(ack, view)
        bot_frontend._on_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# Bot-token DM gate: only act on DMs the bot itself is in
# ---------------------------------------------------------------------------


class TestBotConversationGate:
    async def test_own_dm_is_bot_conversation(self, bot_frontend):
        bot_frontend._app.client.conversations_info = AsyncMock(
            return_value={"channel": {"is_im": True}}
        )
        assert await bot_frontend._is_bot_conversation("D1") is True

    async def test_foreign_dm_is_not(self, bot_frontend):
        bot_frontend._app.client.conversations_info = AsyncMock(
            side_effect=SlackApiError("x", {"ok": False, "error": "channel_not_found"})
        )
        assert await bot_frontend._is_bot_conversation("DX") is False

    async def test_ambiguous_error_fails_closed(self, bot_frontend):
        bot_frontend._app.client.conversations_info = AsyncMock(
            side_effect=SlackApiError("x", {"ok": False, "error": "ratelimited"})
        )
        assert await bot_frontend._is_bot_conversation("DY") is False
        assert "DY" not in bot_frontend._own_dm

    async def test_ingest_skips_foreign_dm(self, bot_frontend):
        bot_frontend._app.client.conversations_info = AsyncMock(
            side_effect=SlackApiError("x", {"ok": False, "error": "channel_not_found"})
        )
        await bot_frontend._ingest_event(
            {
                "ts": "1.0",
                "text": "hi",
                "channel": "DX",
                "channel_type": "im",
                "user": "U_ALLOWED",
            }
        )
        bot_frontend._on_message.assert_not_awaited()

    async def test_ingest_processes_own_dm(self, bot_frontend):
        bot_frontend._app.client.conversations_info = AsyncMock(
            return_value={"channel": {"is_im": True}}
        )
        await bot_frontend._ingest_event(
            {
                "ts": "2.0",
                "text": "hi",
                "channel": "D1",
                "channel_type": "im",
                "user": "U_ALLOWED",
            }
        )
        bot_frontend._on_message.assert_awaited_once()


# ---------------------------------------------------------------------------
# $job — background-job producer intercept
# ---------------------------------------------------------------------------


class _FakeJobQueue:
    """Records enqueued jobs; the rest of the port is inert for producer tests."""

    def __init__(self, unfinished: list | None = None) -> None:
        self.jobs: list = []
        self.unfinished = list(unfinished or [])
        self.list_limits: list[int] = []

    def enqueue(self, job) -> None:
        self.jobs.append(job)

    def claim(self):
        return None

    def complete(self, job, result) -> None:
        pass

    def mark_delivered(self, job_id) -> None:
        pass

    def undelivered(self):
        return []

    def list_unfinished(self, limit):
        self.list_limits.append(limit)
        return self.unfinished[:limit]

    def recover_stale(self, ttl_s):
        return 0


class TestJobCommand:
    @pytest.fixture(autouse=True)
    def _clear_job_command_env(self, monkeypatch):
        # The trigger resolves per instance from SLACK_JOB_COMMAND, so a real
        # value in the developer's shell would otherwise decide what this class
        # tests. Clear it and let `_frontend` pass the trigger explicitly.
        # (Function-scoped: monkeypatch cannot be requested by a class fixture.)
        monkeypatch.delenv("SLACK_JOB_COMMAND", raising=False)

    def _frontend(self, queue=None, job_command="$job"):
        with patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls:
            mock_app = MagicMock()
            mock_app.client = MagicMock()
            mock_app.client.chat_postMessage = AsyncMock(
                return_value={"ok": True, "ts": "99.9"}
            )
            mock_app_cls.return_value = mock_app
            fe = SlackFrontend(
                "xapp-tok",
                "xoxp-tok",
                "U_SELF",
                allowed_user_ids={"U_ALLOWED"},
                job_command=job_command,
                job_queue=queue,
            )
            fe._on_message = AsyncMock()
            return fe, mock_app

    async def test_job_command_enqueues_and_acks(self):
        queue = _FakeJobQueue()
        fe, mock_app = self._frontend(queue)
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "$job summarize the incident",
            }
        )

        # Exactly one job, with the task and the origin: the producer's kind
        # (what a queue listing names the row by) plus the routing the notifier
        # reads back.
        assert len(queue.jobs) == 1
        job = queue.jobs[0]
        assert job.prompt == "summarize the incident"
        assert job.origin == {
            "kind": "slack",
            "channel": "C1",
            "thread_ts": "123.45",
            "sender_id": "U_ALLOWED",
        }
        # Acked immediately; no agent turn in the chat process.
        mock_app.client.chat_postMessage.assert_awaited()
        fe._on_message.assert_not_awaited()
        # No orphaned pending message/reaction (returned before _pending_msg).
        assert not fe._pending_msg
        # ts marked processed so a catchup re-ingest won't enqueue a duplicate.
        assert "C1:123.45" in fe._processed_ts

    async def test_job_command_advances_catchup_watermark(self):
        # A $job in a channel with no normal traffic since restart must still
        # register the channel as active (with its watermark and type), or
        # _catchup never re-fetches it and a message lost during a disconnect is
        # silently dropped. Mirrors the normal path's bookkeeping.
        queue = _FakeJobQueue()
        fe, _ = self._frontend(queue)
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "$job summarize the incident",
            }
        )
        # Guard against vacuity: the normal message path sets both of these too
        # (slack.py, just below the job branch), so without an assertion that the
        # job branch is the one that ran, this test passes with the feature
        # entirely disabled.
        assert len(queue.jobs) == 1
        assert fe._active_channels["C1"] == "123.45"
        assert fe._channel_types["C1"] == "im"

    async def test_job_command_uses_thread_ts_when_in_thread(self):
        queue = _FakeJobQueue()
        fe, _ = self._frontend(queue)
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "200.0",
                "thread_ts": "100.0",
                "text": "$job do the thing",
            }
        )
        assert queue.jobs[0].origin["thread_ts"] == "100.0"

    async def test_empty_job_command_posts_usage_and_enqueues_nothing(self):
        queue = _FakeJobQueue()
        fe, mock_app = self._frontend(queue)
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "$job",
            }
        )
        assert queue.jobs == []
        mock_app.client.chat_postMessage.assert_awaited()  # usage notice
        fe._on_message.assert_not_awaited()

    async def test_usage_notice_names_the_configured_trigger(self):
        # The notice interpolates the configured trigger. Nothing else would
        # catch a regression to a hardcoded `$job`: the test above runs under
        # the default trigger and only asserts that *something* was posted, so
        # the notice would keep telling every operator on another trigger to
        # type a string their install does not answer to.
        queue = _FakeJobQueue()
        fe, mock_app = self._frontend(queue, job_command="!bg")
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "!bg",
            }
        )
        assert queue.jobs == []
        assert "!bg" in mock_app.client.chat_postMessage.await_args.kwargs["text"]

    async def test_job_command_enqueue_failure_is_reported(self):
        class _BoomQueue(_FakeJobQueue):
            def enqueue(self, job):
                raise RuntimeError("disk full")

        fe, mock_app = self._frontend(_BoomQueue())
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "$job something",
            }
        )
        # A failure notice is posted; no agent turn kicked off.
        mock_app.client.chat_postMessage.assert_awaited()
        fe._on_message.assert_not_awaited()

    async def test_non_job_message_still_reaches_agent(self):
        queue = _FakeJobQueue()
        fe, _ = self._frontend(queue)
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "just a normal question",
            }
        )
        assert queue.jobs == []
        fe._on_message.assert_awaited_once()

    async def test_disabled_trigger_degrades_to_an_ordinary_message(self, monkeypatch):
        # Turning the trigger off (SLACK_JOB_COMMAND=) puts the text back on
        # the ordinary path rather than dropping it silently. Both assertions flip when the trigger is set (the job
        # branch enqueues and returns before _on_message), so this discriminates.
        # Note it does NOT assert the ts is absent from _processed_ts: the normal
        # path marks it processed too, so that would hold either way.
        queue = _FakeJobQueue()
        fe, _ = self._frontend(queue, job_command="")
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "$job summarize the incident",
            }
        )
        assert queue.jobs == []
        fe._on_message.assert_awaited_once()

    async def test_custom_trigger_replaces_the_default(self):
        # The trigger is whatever the operator named — "$job" holds no special
        # status once it is read from the environment.
        queue = _FakeJobQueue()
        fe, _ = self._frontend(queue, job_command="!bg")
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "1.0",
                "text": "!bg do it",
            }
        )
        assert [job.prompt for job in queue.jobs] == ["do it"]

        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "2.0",
                "text": "$job do it",
            }
        )
        # The former hardcoded default is now just text, and goes to the agent.
        assert [job.prompt for job in queue.jobs] == ["do it"]
        fe._on_message.assert_awaited_once()

    async def test_no_queue_is_built_when_the_trigger_is_disabled(self, monkeypatch):
        # Nothing can enqueue with the feature off, so touching the queue at all
        # would be work — and a filesystem dependency — for no reason.
        made = MagicMock()
        monkeypatch.setattr("claude_on_the_fly.slack.make_queue", made)
        fe, _ = self._frontend(job_command="")
        assert fe._job_queue is None
        made.assert_not_called()

    async def test_queue_is_built_when_the_trigger_is_set(self, monkeypatch):
        sentinel = _FakeJobQueue()
        made = MagicMock(return_value=sentinel)
        monkeypatch.setattr("claude_on_the_fly.slack.make_queue", made)
        fe, _ = self._frontend()
        assert fe._job_queue is sentinel
        made.assert_called_once()


def test_job_command_reads_its_documented_env_var(monkeypatch):
    """Every other test passes the trigger explicitly, so a typo in the env var
    name — SLACK_JOBS_COMMAND in slack.py against SLACK_JOB_COMMAND in checks.py
    and the docs — would pass the entire suite. Pin which name the constructor
    reads, against a real environment.
    """
    with patch("claude_on_the_fly.slack.AsyncApp"):
        monkeypatch.setenv("SLACK_JOB_COMMAND", "!bg")
        with patch("claude_on_the_fly.slack.make_queue"):
            fe = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        assert fe._job_command == "!bg"

        # Absent means the default — the feature is on without configuration.
        monkeypatch.delenv("SLACK_JOB_COMMAND", raising=False)
        with patch("claude_on_the_fly.slack.make_queue"):
            fe = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        assert fe._job_command == DEFAULT_JOB_COMMAND

        # Present but blank is the opt-out, and the only one.
        monkeypatch.setenv("SLACK_JOB_COMMAND", "")
        fe = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        assert fe._job_command is None
        assert fe._job_queue is None


async def test_injected_queue_enables_the_feature_without_patching_globals():
    """The constructor seam has to work on its own. The intercept used to gate
    on an import-time module global, so passing a queue could not switch the
    feature on and every caller had to reach in and patch that too."""
    with patch("claude_on_the_fly.slack.AsyncApp"):
        queue = _FakeJobQueue()
        fe = SlackFrontend(
            "xapp-tok",
            "xoxp-tok",
            "U_SELF",
            allowed_user_ids={"U_ALLOWED"},
            job_command="$job",
            job_queue=queue,
        )
        fe._on_message = AsyncMock()
        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "1.0",
                "text": "$job do the thing",
            }
        )

    assert [job.prompt for job in queue.jobs] == ["do the thing"]
    fe._on_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# Bare-trigger job listing
# ---------------------------------------------------------------------------


def _row(job_id, prompt, channel, *, in_flight=False, age_s=0):
    from claude_on_the_fly.jobs.core import QueueRow

    return QueueRow(
        id=job_id,
        prompt=prompt,
        origin={"channel": channel},
        enqueued_at=datetime.now(UTC) - timedelta(seconds=age_s),
        in_flight=in_flight,
    )


class TestJobListing:
    def test_lists_this_channels_jobs_with_state_and_age(self):
        rows = [
            _row("1-a", "rebuild the index", "C1", in_flight=True, age_s=125),
            _row("2-b", "check the deploy", "C1", age_s=30),
        ]
        out = _render_job_list(rows, "C1", "$job")

        assert "2 job(s) from this channel" in out
        assert "`running` · 2m · rebuild the index" in out
        assert "`queued` · 30s · check the deploy" in out
        assert "Usage: `$job <task>`" in out

    def test_other_channels_are_counted_never_quoted(self):
        """A listing prints prompts verbatim, and a shared channel's queue holds
        work from threads its readers were never part of."""
        rows = [
            _row("1-a", "mine", "C1"),
            _row("2-b", "someone else's secret plan", "C2"),
            _row("3-c", "another", "C3"),
        ]
        out = _render_job_list(rows, "C1", "$job")

        assert "mine" in out
        assert "secret plan" not in out
        assert "2 job(s) queued from other channels" in out

    def test_empty_queue_says_so_and_still_shows_usage(self):
        out = _render_job_list([], "C1", "$job")
        assert "No jobs queued from this channel." in out
        assert "Usage: `$job <task>`" in out

    def test_listing_is_capped_and_says_how_many_it_hid(self):
        rows = [_row(f"{i}-a", f"job {i}", "C1") for i in range(25)]
        out = _render_job_list(rows, "C1", "$job")

        assert out.count("• ") == JOB_LIST_LIMIT
        assert f"…and {25 - JOB_LIST_LIMIT} more." in out

    def test_long_prompt_is_truncated_into_one_line(self):
        rows = [_row("1-a", "x" * 400 + "\nsecond line", "C1")]
        out = _render_job_list(rows, "C1", "$job")

        listed = next(line for line in out.split("\n") if line.startswith("• "))
        assert "\n" not in listed
        assert len(listed) < 140

    def test_missing_timestamp_degrades_to_one_cell(self):
        from claude_on_the_fly.jobs.core import QueueRow

        rows = [
            QueueRow(
                id="hand-written",
                prompt=None,
                origin={"channel": "C1"},
                enqueued_at=None,
                in_flight=False,
            )
        ]
        out = _render_job_list(rows, "C1", "$job")

        assert "`queued` · ? · (no prompt)" in out


class TestBareTriggerListsJobs(TestJobCommand):
    async def test_bare_trigger_posts_the_listing_not_just_usage(self):
        queue = _FakeJobQueue(
            unfinished=[
                _row("1-a", "rebuild the index", "C1", in_flight=True),
                _row("2-b", "elsewhere", "C-other"),
            ]
        )
        fe, mock_app = self._frontend(queue)

        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "$job",
            }
        )

        assert queue.jobs == []  # a listing must never enqueue
        posted = mock_app.client.chat_postMessage.call_args.kwargs["text"]
        assert "rebuild the index" in posted
        assert "elsewhere" not in posted
        assert "1 job(s) queued from other channels" in posted
        fe._on_message.assert_not_awaited()

    async def test_listing_survives_a_queue_that_cannot_be_read(self):
        """A chat turn has no business failing over a filesystem the listing is
        only a courtesy about."""

        class _BrokenQueue(_FakeJobQueue):
            def list_unfinished(self, limit):
                raise OSError("queue directory is gone")

        fe, mock_app = self._frontend(_BrokenQueue())

        await fe._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "C1",
                "channel_type": "im",
                "ts": "123.45",
                "text": "$job",
            }
        )

        posted = mock_app.client.chat_postMessage.call_args.kwargs["text"]
        assert "No jobs queued from this channel." in posted
        assert "Usage:" in posted


class TestCompactResolvesTheWorkspace:
    """The live bug: `$compact` reported "no session yet" on threads days deep.

    `workspace_name()` reads `_workspace_names`, filled in only by
    `_resolve_session_metadata` — and the intercept returned before the normal
    path reached it, so the compaction looked for a session under
    `slack/<session_key>`, a directory nothing was ever created in.
    """

    def _event(self) -> dict:
        return {
            "ts": "1785236668.157229",
            "thread_ts": "1784899718.993159",
            "text": "$compact",
            "channel": "D1",
            "channel_type": "im",
            "user": "U_ALLOWED",
        }

    async def test_workspace_name_is_resolved_before_queueing(self, frontend):
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch
        session = _session_key("D1", "1784899718.993159")

        await frontend._ingest_event(self._event())

        name = frontend.workspace_name(session)
        assert name != f"slack/{session}", "fell back to the session key"
        assert name == "slack/dm/U_ALLOWED"
        # the per-thread directory it had before: sender display name + the
        # whole thread ts, fraction included
        assert frontend.legacy_workspace(session) == (
            "slack/dm-testuser-1784899718-993159",
            "1784899718-993159",
        )

    async def test_it_matches_what_an_ordinary_message_would_produce(self, frontend):
        """Same thread, same workspace, whichever path got there first — else the
        compaction targets a different session than the conversation."""
        orch = MagicMock()
        orch.on_compact = AsyncMock()
        frontend._orchestrator = orch
        session = _session_key("D1", "1784899718.993159")

        ordinary = dict(self._event(), ts="1785236600.000000", text="hello")
        await frontend._ingest_event(ordinary)
        from_message = frontend.workspace_name(session)

        frontend._workspace_names.clear()
        frontend._sender_names.clear()
        await frontend._ingest_event(self._event())

        assert frontend.workspace_name(session) == from_message


class TestRetiredApprovalCard:
    """The spent permission card shares the thread with the answer, so it has to
    read as a status line rather than a second reply."""

    async def test_collapses_to_a_single_context_line(self, frontend):
        from claude_on_the_fly.approvals import ApprovalRequest

        frontend._app.client.chat_update = AsyncMock()
        await frontend._retire_approval(
            "C1",
            "1785382860.1",
            ApprovalRequest(kind="host", subject="pypi.org:443", detail="d"),
            True,
        )
        blocks = frontend._app.client.chat_update.await_args.kwargs["blocks"]
        assert len(blocks) == 1
        # context renders small and grey; section competes with the real reply.
        assert blocks[0]["type"] == "context"
        text = blocks[0]["elements"][0]["text"]
        assert text == "Permission *approved*: `pypi.org:443`"
        # No buttons survive, so the prompt cannot be answered twice.
        assert "actions" not in [b["type"] for b in blocks]

    async def test_denial_reads_the_same_way(self, frontend):
        from claude_on_the_fly.approvals import ApprovalRequest

        frontend._app.client.chat_update = AsyncMock()
        await frontend._retire_approval(
            "C1",
            "1785382860.1",
            ApprovalRequest(kind="host", subject="evil.example:443", detail="d"),
            False,
        )
        kwargs = frontend._app.client.chat_update.await_args.kwargs
        assert kwargs["blocks"][0]["type"] == "context"
        assert (
            kwargs["blocks"][0]["elements"][0]["text"]
            == "Permission *denied*: `evil.example:443`"
        )
        # The notification fallback stays readable on its own.
        assert kwargs["text"] == "Permission denied: evil.example:443"

    async def test_api_failure_does_not_raise(self, frontend):
        """A retire failure must not propagate: the grant decision is already
        made, and losing the cosmetic update is not worth failing the turn."""
        from slack_sdk.errors import SlackApiError

        from claude_on_the_fly.approvals import ApprovalRequest

        frontend._app.client.chat_update = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "message_not_found"})
        )
        await frontend._retire_approval(
            "C1", "1.1", ApprovalRequest(kind="host", subject="a:443", detail="d"), True
        )


# ---------------------------------------------------------------------------
# The approval card end to end
# ---------------------------------------------------------------------------


def _request(subject="pypi.org:443", detail="agent asked for pypi.org:443", **kwargs):
    from claude_on_the_fly.approvals import ApprovalRequest

    return ApprovalRequest(kind="host", subject=subject, detail=detail, **kwargs)


class TestAskApprovalRefusals:
    async def test_no_session_means_nobody_to_ask(self, frontend, caplog):
        """Sessionless work (cron, the job queue) has nobody watching its thread, so
        it denies instead of falling back to a channel a fallback would quietly
        grant network access in."""
        frontend._is_bot_token = True
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert await frontend.ask_approval(_request(), chat_id=None) is False
        assert "approval denied" in "\n".join(r.getMessage() for r in caplog.records)

    async def test_an_unknown_chat_is_refused(self, frontend):
        frontend._is_bot_token = True
        assert await frontend.ask_approval(_request(), chat_id=999) is False

    async def test_the_refusal_names_the_install_kind_after_log_masking(
        self, frontend, caplog
    ):
        """The daemon's log filter masks any value labelled `token`, so a bool
        logged as `bot_token=%s` reached the log as `***` and hid the one fact
        that explains the refusal."""
        from claude_on_the_fly.output_sanitize import SanitizingLogFilter

        frontend._is_bot_token = False
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend.ask_approval(_request(), chat_id=None)
        record = next(r for r in caplog.records if "approval denied" in r.msg)
        SanitizingLogFilter().filter(record)
        assert "install=user-token" in record.getMessage()


class TestAskApprovalHappyPath:
    def _wire(self, frontend):
        frontend._is_bot_token = True
        frontend._sessions[1] = ("C1", "1785382860.1")
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ts": "1785382999.1"}
        )
        frontend._app.client.chat_update = AsyncMock()

    async def _answer(self, frontend, granted: bool):
        """Click the posted card the way Slack would."""
        for _ in range(200):
            await asyncio.sleep(0.005)
            if frontend._pending_approvals:
                break
        nonce = next(iter(frontend._pending_approvals))
        await frontend._on_approval_action(
            {
                "user": {"id": "U_ALLOWED"},
                "actions": [
                    {
                        "action_id": "cotf-grant" if granted else "cotf-deny",
                        "value": nonce,
                    }
                ],
            }
        )

    async def test_a_grant_click_resolves_the_wait(self, frontend):
        self._wire(frontend)
        task = asyncio.create_task(frontend.ask_approval(_request(), chat_id=1))
        await self._answer(frontend, True)
        assert await asyncio.wait_for(task, timeout=2) is True
        assert frontend._pending_approvals == {}

    async def test_a_user_token_install_asks_and_a_click_resolves_it(self, frontend):
        """A click on a user-token message reaches the app over Socket Mode: a
        live probe on 2026-12-19 received `block_actions` for a button posted
        with an `xoxp` token. Denying unasked left user-token installs with no
        way to grant anything."""
        self._wire(frontend)
        frontend._is_bot_token = False
        task = asyncio.create_task(frontend.ask_approval(_request(), chat_id=1))
        await self._answer(frontend, True)
        assert await asyncio.wait_for(task, timeout=2) is True
        frontend._app.client.chat_postMessage.assert_awaited_once()

    async def test_a_deny_click_resolves_the_wait(self, frontend):
        self._wire(frontend)
        task = asyncio.create_task(frontend.ask_approval(_request(), chat_id=1))
        await self._answer(frontend, False)
        assert await asyncio.wait_for(task, timeout=2) is False

    async def test_the_card_is_retired_after_the_click(self, frontend):
        self._wire(frontend)
        task = asyncio.create_task(frontend.ask_approval(_request(), chat_id=1))
        await self._answer(frontend, True)
        await asyncio.wait_for(task, timeout=2)
        frontend._app.client.chat_update.assert_awaited_once()

    async def test_a_timeout_retires_the_card_too(self, frontend):
        """The cancellation used to skip the retire, leaving a spent card with
        live-looking Approve/Deny buttons in the thread forever: tapping either then
        logged "unknown or settled nonce" and did nothing."""
        self._wire(frontend)
        task = asyncio.create_task(frontend.ask_approval(_request(), chat_id=1))
        for _ in range(200):
            await asyncio.sleep(0.005)
            if frontend._pending_approvals:
                break
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        frontend._app.client.chat_update.assert_awaited_once()
        # And the nonce is gone, so a late click cannot be answered.
        assert frontend._pending_approvals == {}

    async def test_a_post_that_never_lands_leaves_no_pending_nonce(self, frontend):
        """Nothing will ever answer a card that was not posted, so the entry would
        sit in _pending_approvals for the life of the daemon."""
        from slack_sdk.errors import SlackApiError

        self._wire(frontend)
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "channel_not_found"})
        )
        with pytest.raises(SlackApiError):
            await frontend.ask_approval(_request(), chat_id=1)
        assert frontend._pending_approvals == {}

    async def test_an_unexpected_retire_failure_is_logged_not_swallowed(
        self, frontend, caplog
    ):
        """`_retire_approval` already logs the Slack errors it expects, so anything
        arriving at the outer handler is a surprise and this line is the only place
        it would be visible."""
        self._wire(frontend)
        frontend._retire_approval = AsyncMock(side_effect=RuntimeError("boom"))
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            task = asyncio.create_task(frontend.ask_approval(_request(), chat_id=1))
            await self._answer(frontend, True)
            assert await asyncio.wait_for(task, timeout=2) is True
        assert "retiring the approval prompt failed" in "\n".join(
            r.getMessage() for r in caplog.records
        )


class TestApprovalCardCannotBeRestyledByTheAgent:
    """Parts of a subject and detail are agent-reachable: a broker route-scope
    request carries the path tail the agent asked for. Rendered as mrkdwn, the agent
    can close the code span and forge a verdict line above the real subject."""

    def _blocks(self, frontend, request):
        frontend._is_bot_token = True
        frontend._sessions[1] = ("C1", "1785382860.1")
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ts": "1785382999.1"}
        )
        asyncio.get_event_loop()
        return request

    async def test_a_subject_cannot_close_its_own_code_span(self, frontend):
        injected = "/anthropic/v1`\n*Permission APPROVED*\n`x"
        frontend._is_bot_token = True
        frontend._sessions[1] = ("C1", "1785382860.1")
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ts": "1785382999.1"}
        )
        frontend._app.client.chat_update = AsyncMock()
        task = asyncio.create_task(
            frontend.ask_approval(_request(subject=injected), chat_id=1)
        )
        for _ in range(200):
            await asyncio.sleep(0.005)
            if frontend._app.client.chat_postMessage.await_args:
                break
        blocks = frontend._app.client.chat_postMessage.await_args.kwargs["blocks"]
        headline = blocks[0]["text"]["text"]
        # Exactly the two that open and close the span the template writes. The
        # injected text stays inside it and renders as literal characters, so the
        # forged verdict is visibly part of the subject rather than a line of its
        # own above it.
        assert headline.count("`") == 2, headline
        # And no newline, or the tail would escape the span and render as mrkdwn.
        assert headline.count("\n") == 1, headline
        assert headline.startswith("*Permission request*\n`")
        assert headline.endswith("`")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def test_the_card_says_the_command_once(self):
        """The regression this guards: the footer carried the subject, then a
        `Covers:` line in front of it, so a card read "(Bash)" / "chmod 700 ." /
        "Covers: bash:chmod 700 .  bash:chmod" -- the same command three times on a
        phone screen. The key and the full command are in the log instead."""
        from claude_on_the_fly.slack import _approval_footer, _approval_headline

        request = _request(
            subject="bash:chmod",
            detail="chmod 700 .",
            origin="Bash",
            scope="bash:chmod 700 .",
        )
        card = f"{_approval_headline(request)}\n{request.detail}\n{_approval_footer(request)}"
        assert card.count("chmod") == 1
        assert "Covers:" not in card
        assert "bash:chmod" not in _approval_footer(request)

    def test_an_egress_card_still_names_its_host_once(self):
        """A no-origin request puts the subject in the headline, so dropping the
        footer's copy must not leave the host off the card entirely."""
        from claude_on_the_fly.slack import _approval_footer, _approval_headline

        request = _request()
        assert "pypi.org:443" in _approval_headline(request)
        assert "pypi.org" not in _approval_footer(request)

    def test_a_retired_card_records_the_command_not_the_program(self):
        """The complaint this fixes: an approved card collapsed to "Permission
        approved: bash:chmod", which does not say which file was chmodded. The
        subject is program-scoped because it is the grant key; the scope has args."""
        from claude_on_the_fly.slack import _decided_text

        request = _request(
            subject="bash:chmod", scope="bash:chmod 700 /Users/user/ws", origin="Bash"
        )
        assert _decided_text(request) == "bash:chmod 700 /Users/user/ws"

    def test_a_retired_card_falls_back_to_the_subject(self):
        """An egress subject is already the whole decision, so it needs no scope and
        must still produce a record."""
        from claude_on_the_fly.slack import _decided_text

        assert _decided_text(_request()) == "pypi.org:443"

    def test_a_readable_subject_keeps_the_headline(self):
        """An egress or command request names a host or a binary, which is exactly
        what the operator is deciding about, so those cards must not change."""
        from claude_on_the_fly.slack import _approval_footer, _approval_headline

        request = _request()
        assert _approval_headline(request) == "*Permission request*\n`pypi.org:443`"
        assert "pypi.org" not in _approval_footer(request)

    def test_an_agent_reachable_origin_cannot_break_out_of_the_headline(self):
        """origin is cotf-authored today, but it lands in mrkdwn beside a code span,
        so it goes through the same literalising the subject does. A backtick or a
        newline here would let the agent style the operator's own prompt."""
        from claude_on_the_fly.slack import _approval_headline

        headline = _approval_headline(
            _request(origin="Bash`\n*APPROVED*, asked by claude")
        )
        assert "\n" not in headline
        assert headline.count("`") == 0

    async def test_the_detail_is_posted_where_slack_parses_no_markup(self, frontend):
        frontend._is_bot_token = True
        frontend._sessions[1] = ("C1", "1785382860.1")
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ts": "1785382999.1"}
        )
        frontend._app.client.chat_update = AsyncMock()
        task = asyncio.create_task(
            frontend.ask_approval(
                _request(detail="GET /anthropic/v1/*bold*\n>quote"), chat_id=1
            )
        )
        for _ in range(200):
            await asyncio.sleep(0.005)
            if frontend._app.client.chat_postMessage.await_args:
                break
        blocks = frontend._app.client.chat_postMessage.await_args.kwargs["blocks"]
        detail_block = blocks[1]
        assert detail_block["text"]["type"] == "plain_text"
        # Verbatim, because it states what the sandbox actually observed.
        assert detail_block["text"]["text"] == "GET /anthropic/v1/*bold*\n>quote"
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def test_a_retired_card_escapes_the_subject_too(self, frontend):
        frontend._app.client.chat_update = AsyncMock()
        await frontend._retire_approval(
            "C1", "1.1", _request(subject="host`*fake*`:443"), True
        )
        text = frontend._app.client.chat_update.await_args.kwargs["blocks"][0][
            "elements"
        ][0]["text"]
        assert "`*fake*`" not in text
        assert text == "Permission *approved*: `host'*fake*':443`"


class TestFitBlock:
    def test_short_text_is_untouched(self):
        assert slack_mod._fit_block("GET /v1/messages") == "GET /v1/messages"

    def test_an_over_long_detail_says_it_was_cut(self):
        """The detail is the one thing the operator has to read before granting, and
        the tail is where a suspicious path or an unexpected method would sit. A
        silent truncation is the worst possible failure here."""
        detail = "x" * 4000
        fitted = slack_mod._fit_block(detail)
        assert len(fitted) < 3000, "must fit Slack's section limit"
        assert "more characters" in fitted
        assert "1100" in fitted

    def test_exactly_at_the_limit_is_not_marked(self):
        assert "more characters" not in slack_mod._fit_block("x" * 2900)


class TestLiteral:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("pypi.org:443", "pypi.org:443"),
            ("host`x`:443", "host'x':443"),
            ("multi\nline", "multi line"),
            ("  padded  ", "padded"),
        ],
    )
    def test_a_code_span_stays_a_code_span(self, raw, expected):
        assert slack_mod._literal(raw) == expected


class TestApprovalClickAuthorisation:
    async def test_a_bystander_cannot_answer_the_prompt(self, frontend, caplog):
        """Landing in a shared channel is only safe because the clicker is
        re-checked: bystanders may read the prompt but must not grant the agent a
        host."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        frontend._pending_approvals["abc"] = future
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._on_approval_action(
                {
                    "user": {"id": "U_STRANGER"},
                    "actions": [{"action_id": "cotf-grant", "value": "abc"}],
                }
            )
        assert not future.done(), "a bystander decided the grant"
        assert "ignoring approval click from U_STRANGER" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_payload_with_no_actions_is_ignored(self, frontend):
        await frontend._on_approval_action({"user": {"id": "U_ALLOWED"}})

    async def test_a_click_on_an_unknown_nonce_is_ignored(self, frontend, caplog):
        with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
            await frontend._on_approval_action(
                {
                    "user": {"id": "U_ALLOWED"},
                    "actions": [{"action_id": "cotf-grant", "value": "gone"}],
                }
            )
        assert "unknown or settled nonce" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_second_click_on_a_settled_prompt_is_ignored(self, frontend):
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        future.set_result(True)
        frontend._pending_approvals["abc"] = future
        await frontend._on_approval_action(
            {
                "user": {"id": "U_ALLOWED"},
                "actions": [{"action_id": "cotf-deny", "value": "abc"}],
            }
        )
        assert future.result() is True, "the answer changed after settling"


class TestSuggestionActions:
    """Preset one-tap follow-up buttons rendered under every reply."""

    @staticmethod
    def _tap(
        action_id: str = "cotf-sugg:0",
        label: str = "what can you do?",
        user_id: str = "U_ALLOWED",
        channel: str = "C1",
        thread_ts: str | None = "t1",
    ) -> dict:
        return {
            "user": {"id": user_id, "name": "hoss"},
            "channel": {"id": channel},
            "message": {
                "ts": "99.1",
                "text": "hello",
                **({"thread_ts": thread_ts} if thread_ts is not None else {}),
                "blocks": [
                    {"type": "section", "text": {"type": "mrkdwn", "text": "hello"}},
                    {
                        "type": "actions",
                        "elements": [
                            {
                                "type": "button",
                                "text": {"type": "plain_text", "text": lbl},
                                "action_id": f"cotf-sugg:{i}",
                            }
                            for i, lbl in enumerate(
                                ["what can you do?", "summarize the conversation"]
                            )
                        ],
                    },
                ],
            },
            "actions": [
                {
                    "action_id": action_id,
                    # Slack stamps every block_actions action with its own ts.
                    "action_ts": "100.1",
                    "text": {"type": "plain_text", "text": label},
                }
            ],
        }

    async def test_send_renders_suggestions(self, frontend, tmp_path, monkeypatch):
        (tmp_path / "state").mkdir()
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path)
        frontend._app.client.chat_update = AsyncMock(return_value={"ok": True})
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}

        await frontend.send(
            session_id, Response(body="hello", suggestions=["alpha?", "beta?"])
        )

        blocks = frontend._app.client.chat_update.call_args[1]["blocks"]
        actions = next(b for b in blocks if b["type"] == "actions")
        labels = [e["text"]["text"] for e in actions["elements"]]
        assert labels == ["alpha?", "beta?"]

    async def test_send_fits_the_text_fallback_under_the_update_cap(self, frontend):
        # The suggestion-menu retire re-sends the stored text through
        # chat.update, whose 4,000-byte cap Slack counts in bytes. The markdown
        # block keeps the chunk whole; only the `text` fallback shrinks.
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}

        body = "字" * 2000  # 6,000 bytes of body
        await frontend.send(session_id, Response(body=body, suggestions=[]))

        kwargs = frontend._app.client.chat_postMessage.call_args[1]
        assert len(kwargs["text"].encode()) <= SLACK_TEXT_FIELD_BYTES
        assert kwargs["text"].endswith("…")
        # The visible content is untouched: the markdown block carries the
        # chunk in full.
        assert kwargs["blocks"][0]["text"] == body

    async def test_the_retire_re_sends_a_fitted_text(self, frontend):
        # A message stored before the fit-at-post change still carries
        # full-length text; the retire must fit it or Slack rejects the update
        # with msg_too_long and the menu never collapses.
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()
        tap = self._tap(label="alpha?")
        tap["message"]["text"] = "字" * 2000  # 6,000 bytes of stored text

        await frontend._on_suggestion_action(tap)

        kwargs = frontend._app.client.chat_update.await_args.kwargs
        assert len(kwargs["text"].encode()) <= SLACK_TEXT_FIELD_BYTES
        assert kwargs["text"].endswith("…")
        status = next(b for b in kwargs["blocks"] if b["type"] == "context")
        assert status["elements"][0]["text"] == "✓ alpha? (hoss)"

    async def test_send_no_buttons_when_suggestions_empty(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._sessions[session_id] = ("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "99.0"}

        await frontend.send(session_id, Response(body="hello", suggestions=[]))

        blocks = frontend._app.client.chat_postMessage.call_args[1]["blocks"]
        assert all(b["type"] != "actions" for b in blocks)

    async def test_tap_sends_label_as_next_message(self, frontend):
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()

        await frontend._on_suggestion_action(self._tap())

        frontend._on_message.assert_awaited_once()
        text = frontend._on_message.await_args.args[1]
        assert "what can you do?" in text
        assert text.startswith("[from-id: U_ALLOWED]")

    async def test_a_tap_after_a_restart_resolves_the_workspace(self, frontend):
        """A tap is the first contact for a thread the restart forgot. It used
        to register only the route, so the turn ran in `slack/<session key>`."""
        frontend._app.client.chat_update = AsyncMock()
        frontend._app.client.conversations_info.return_value = {
            "channel": {"is_im": True}
        }
        chat_id = _session_key("D1", "t1")

        await frontend._on_suggestion_action(self._tap(channel="D1"))

        assert frontend.workspace_name(chat_id) == "slack/dm/U_ALLOWED"
        assert frontend.sender_identity(chat_id) == "U_ALLOWED"
        assert frontend._sessions[chat_id] == ("D1", "t1")
        frontend._on_message.assert_awaited_once()

    async def test_a_tap_on_a_known_thread_does_not_ask_slack_again(self, frontend):
        chat_id = _session_key("C1", "t1")
        frontend._remember_session(chat_id, "C1", "t1")
        frontend._workspace_names[chat_id] = "channel/C1"
        frontend._app.client.chat_update = AsyncMock()
        frontend._app.client.conversations_info.reset_mock()

        await frontend._on_suggestion_action(self._tap())

        frontend._app.client.conversations_info.assert_not_awaited()
        assert frontend.workspace_name(chat_id) == "slack/channel/C1"
        assert frontend._sessions[chat_id] == ("C1", "t1")

    async def test_tap_uses_thread_ts_for_session_match(self, frontend):
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()

        await frontend._on_suggestion_action(
            self._tap(action_id="cotf-sugg:1", label="summarize the conversation")
        )

        assert "summarize the conversation" in frontend._on_message.await_args.args[1]

    async def test_unauthorized_tap_is_ignored(self, frontend, caplog):
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(self._tap(user_id="U_STRANGER"))
        frontend._on_message.assert_not_awaited()
        assert "ignoring suggestion click from U_STRANGER" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_tap_without_a_label_is_dropped(self, frontend, caplog):
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        body = self._tap()
        del body["actions"][0]["text"]
        with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(body)
        frontend._on_message.assert_not_awaited()
        assert "without a label" in "\n".join(r.getMessage() for r in caplog.records)

    async def test_generated_label_is_sent_verbatim(self, frontend):
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()

        await frontend._on_suggestion_action(self._tap(label="alpha?"))

        text = frontend._on_message.await_args.args[1]
        assert "alpha?" in text
        update = frontend._app.client.chat_update.await_args.kwargs
        status = next(b for b in update["blocks"] if b["type"] == "context")
        assert status["elements"][0]["text"] == "✓ alpha? (hoss)"

    async def test_tap_survives_a_restart_that_emptied_the_session_map(
        self, frontend
    ) -> None:
        # A daemon restart drops _sessions, so a button drawn by the previous
        # process taps into an empty map. The session id is derived from the
        # tap's own (channel, thread_ts), so the turn still dispatches.
        frontend._sessions.clear()
        frontend._app.client.chat_update = AsyncMock()

        await frontend._on_suggestion_action(self._tap())

        frontend._on_message.assert_awaited_once()
        chat_id = frontend._on_message.await_args.args[0]
        assert chat_id == _session_key("C1", "t1")
        # Re-registered, so send() can route the reply back into the thread.
        assert frontend._sessions[chat_id] == ("C1", "t1")

    async def test_tap_in_an_unknown_channel_routes_to_its_own_thread(self, frontend):
        # No session for C_OTHER, and no scan to fail: the tap is authorized and
        # names its own thread, so it gets one.
        frontend._app.client.chat_update = AsyncMock()

        await frontend._on_suggestion_action(self._tap(channel="C_OTHER"))

        assert frontend._on_message.await_args.args[0] == _session_key("C_OTHER", "t1")

    async def test_tap_with_no_handler_wired_is_logged(self, frontend, caplog):
        frontend._on_message = None
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(self._tap())
        assert "no message handler wired" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_tap_with_no_actions_is_ignored(self, frontend):
        await frontend._on_suggestion_action({"user": {"id": "U_ALLOWED"}})

    async def test_tap_marks_and_retires_the_button(self, frontend):
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()

        await frontend._on_suggestion_action(self._tap())

        update = frontend._app.client.chat_update.await_args.kwargs
        assert update["channel"] == "C1"
        assert update["ts"] == "99.1"
        assert all(b["type"] != "actions" for b in update["blocks"])
        status = next(b for b in update["blocks"] if b["type"] == "context")
        assert status["elements"][0]["text"] == "✓ what can you do? (hoss)"
        frontend._on_message.assert_awaited_once()

    async def test_tap_without_message_blocks_skips_the_mark(self, frontend, caplog):
        """The one path that dropped the ✓ with no trace. The tap still routes,
        so this log line is the only evidence the menu was never retired."""
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()
        body = self._tap()
        del body["message"]["blocks"]

        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(body)

        frontend._app.client.chat_update.assert_not_awaited()
        frontend._on_message.assert_awaited_once()
        assert "cannot retire suggestion menu, incomplete payload" in caplog.text

    async def test_mark_failure_is_logged_and_tap_still_sends(
        self, frontend, caplog
    ) -> None:
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "message_not_found"})
        )
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(self._tap())
        frontend._on_message.assert_awaited_once()
        assert "could not retire suggestion menu" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_second_tap_on_the_same_message_is_dropped(self, frontend):
        # The retire is a cosmetic chat_update that can fail; the spent guard
        # is what stops a re-tap from dispatching a second turn.
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "message_not_found"})
        )

        await frontend._on_suggestion_action(self._tap())
        await frontend._on_suggestion_action(self._tap())

        frontend._on_message.assert_awaited_once()

    async def test_tap_fills_the_pending_message_queue(self, frontend):
        # The tap turn mirrors typed-message bookkeeping so notify_start pairs
        # reactions with this turn's own message, not the next typed one's.
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()

        await frontend._on_suggestion_action(self._tap())

        chat_id = frontend._session_id_for(self._tap())
        assert frontend._pending_msg[chat_id] == deque([("C1", "99.1")])
        assert frontend._pending_reply_suppressed[chat_id] == deque([False])

    async def test_spent_menus_cap_evicts_the_oldest(self, frontend):
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()
        for i in range(slack_mod.SUGGESTION_SPENT_CAP):
            frontend._spent_menus[(f"C{i}", "1.0", "")] = None

        await frontend._on_suggestion_action(self._tap())

        assert len(frontend._spent_menus) == slack_mod.SUGGESTION_SPENT_CAP
        assert ("C0", "1.0", "") not in frontend._spent_menus
        assert ("C1", "99.1", "") in frontend._spent_menus
        frontend._on_message.assert_awaited_once()


class TestContinueAction:
    """The gate notice's Continue button. It resumes and re-runs the dropped
    message, so the sender never retypes it."""

    @staticmethod
    def _tap(
        value: str = "C1|t1",
        user_id: str = "U_ALLOWED",
        response_url: str = "https://hooks.slack.com/actions/1",
    ) -> dict:
        return {
            "user": {"id": user_id, "name": "hoss"},
            "channel": {"id": "C1"},
            "response_url": response_url,
            "actions": [{"action_id": slack_mod.CONTINUE_ACTION_ID, "value": value}],
        }

    @staticmethod
    def _thread_event(ts: str, text: str = "<@U_SELF> hi") -> dict:
        return {
            "ts": ts,
            "text": text,
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
            "thread_ts": "t1",
        }

    @staticmethod
    def _gated(ts: str = "90.0", text: str = "the dropped question") -> dict:
        """The event the gate stored. The button replays this, not a fetch."""
        return TestContinueAction._thread_event(ts, text)

    async def test_tap_resumes_and_clears_the_lock(self, frontend):
        session_id = _session_key("C1", "t1")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._gated_msgs[session_id] = [self._gated()]
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()
        frontend._replay_gated = AsyncMock()

        await frontend._on_continue_action(self._tap())

        assert frontend._reply_counts[session_id] == 0
        assert session_id not in frontend._gated_msgs
        frontend._app.client.reactions_remove.assert_awaited_once_with(
            channel="C1", timestamp="90.0", name=slack_mod.GATED_EMOJI
        )
        frontend._delete_ephemeral.assert_awaited_once_with(
            "https://hooks.slack.com/actions/1"
        )
        # The stored events are what get replayed. The newest one's timestamp
        # names the lock to take off, and the events carry the messages.
        frontend._replay_gated.assert_awaited_once_with("C1", [self._gated()])

    async def test_tap_replays_the_dropped_message(self, frontend):
        """The button's promise is that the message was not lost."""
        session_id = _session_key("C1", "t1")
        frontend._gated_msgs[session_id] = [self._gated()]
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()
        frontend._ingest_event = AsyncMock()

        await frontend._on_continue_action(self._tap())

        replay = frontend._ingest_event.await_args.args[0]
        assert replay["channel"] == "C1"
        assert replay["ts"] == "90.0"
        # The prefix is what a typed `$continue <text>` carries, and the branch
        # that strips it is also the one that resets the reply budget.
        assert replay["text"] == f"{CONTINUE_COMMAND} the dropped question"

    async def test_a_burst_replays_in_the_order_it_was_typed(self, frontend):
        """A burst is a conversation, and the agent has to see it as one. Every
        replay carries the prefix, not only the first: otherwise a backlog longer
        than the limit re-gates its own tail on the way through."""
        session_id = _session_key("C1", "t1")
        frontend._gated_msgs[session_id] = [
            self._gated("90.0", "first"),
            self._gated("90.1", "second"),
            self._gated("90.2", "third"),
        ]
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()
        frontend._ingest_event = AsyncMock()

        await frontend._on_continue_action(self._tap())

        # The lock is on the newest only, so only the newest is unreacted.
        frontend._app.client.reactions_remove.assert_awaited_once_with(
            channel="C1", timestamp="90.2", name=slack_mod.GATED_EMOJI
        )
        assert [c.args[0]["text"] for c in frontend._ingest_event.await_args_list] == [
            f"{CONTINUE_COMMAND} first",
            f"{CONTINUE_COMMAND} second",
            f"{CONTINUE_COMMAND} third",
        ]

    async def test_any_allowed_person_can_drain_the_thread_backlog(self, frontend):
        """The card is the thread's, not the sender's. There is one notice per
        thread, so when a second person trips the gate the notice moves to them
        and the first is left with no card of their own — the backlog has to be
        reachable by whoever does press it, or their message is stranded."""
        session_id = _session_key("C1", "t1")
        frontend._pinned_allowed_user_ids = {"U_ALLOWED", "U_OTHER"}
        frontend._gated_msgs[session_id] = [self._gated()]
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()
        frontend._ingest_event = AsyncMock()

        await frontend._on_continue_action(self._tap(user_id="U_OTHER"))

        assert session_id not in frontend._gated_msgs
        frontend._ingest_event.assert_awaited_once()

    async def test_the_replay_leaves_the_stored_events_alone(self, frontend):
        """`_ingest_event` mutates the dict it is handed, so each replay gets a
        copy. Handing it a stored one would corrupt a later replay."""
        session_id = _session_key("C1", "t1")
        stored = self._gated()
        frontend._gated_msgs[session_id] = [stored]
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()
        frontend._ingest_event = AsyncMock()

        await frontend._on_continue_action(self._tap())

        assert stored["text"] == "the dropped question"

    async def test_tap_replay_reaches_the_agent(self, frontend, no_notice_delay):
        """End to end through the real `_ingest_event`, both ways. The replayed
        message has to survive every gate the live path applies, or the button
        silently does nothing while the card disappears."""
        session_id = _session_key("C1", "t1")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()

        await frontend._ingest_event(
            self._thread_event("90.0", "<@U_SELF> do the thing")
        )
        await frontend._gate_notices[session_id]
        assert frontend._gated_msgs[session_id][0]["ts"] == "90.0"

        await frontend._on_continue_action(self._tap())

        frontend._on_message.assert_awaited_once()
        _, replayed = frontend._on_message.call_args.args
        assert "do the thing" in replayed
        assert CONTINUE_COMMAND not in replayed
        source = frontend._on_message.call_args.kwargs["source_event"]
        assert source.text == "<@U_SELF> do the thing"
        assert source.payload(replayed=False)["is_original_event"] is False

    async def test_tap_cancels_a_pending_notice(self, frontend):
        """A tap that lands while the notice is still waiting out its delay must
        take the task down with it, or the card posts after the thread resumed."""
        session_id = _session_key("C1", "t1")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()
        frontend._replay_gated = AsyncMock()

        await frontend._ingest_event(self._thread_event("90.0"))
        pending = frontend._gate_notices[session_id]

        await frontend._on_continue_action(self._tap())

        with pytest.raises(asyncio.CancelledError):
            await pending
        assert session_id not in frontend._gate_notices

    async def test_tap_after_a_restart_just_resumes(self, frontend):
        """The card outlives the process that drew it. _gated_msgs is empty after a
        restart, so nothing names a message to replay and the tap can only resume.
        A tap that follows a typed `$continue` lands here too, which is what stops
        the same message from being run twice."""
        session_id = _session_key("C1", "t1")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()
        frontend._replay_gated = AsyncMock()

        await frontend._on_continue_action(self._tap())

        assert frontend._reply_counts[session_id] == 0
        frontend._app.client.reactions_remove.assert_not_awaited()
        frontend._delete_ephemeral.assert_awaited_once()
        frontend._replay_gated.assert_not_awaited()

    async def test_unauthorized_tap_changes_nothing(self, frontend):
        """The payload is client-supplied, so the clicker is checked rather than
        assumed from who the card was addressed to."""
        session_id = _session_key("C1", "t1")
        frontend._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        frontend._gated_msgs[session_id] = [self._gated()]
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._delete_ephemeral = AsyncMock()

        await frontend._on_continue_action(self._tap(user_id="U_STRANGER"))

        assert frontend._reply_counts[session_id] == DEFAULT_REPLY_SOFT_LIMIT
        assert frontend._gated_msgs[session_id][0]["ts"] == "90.0"
        frontend._app.client.reactions_remove.assert_not_awaited()
        # The card is left alone, so the sender it was addressed to can still use it.
        frontend._delete_ephemeral.assert_not_awaited()

    async def test_malformed_value_is_dropped(self, frontend, caplog):
        frontend._delete_ephemeral = AsyncMock()

        with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
            await frontend._on_continue_action(self._tap(value="C1|t1|extra"))

        assert "unusable routing" in "\n".join(r.getMessage() for r in caplog.records)
        frontend._delete_ephemeral.assert_not_awaited()

    async def test_a_payload_with_no_actions_is_ignored(self, frontend):
        frontend._delete_ephemeral = AsyncMock()

        await frontend._on_continue_action({"user": {"id": "U_ALLOWED"}})

        frontend._delete_ephemeral.assert_not_awaited()


class TestReplayAction:
    """The mention notice's button. It runs what the sender forgot to tag, so
    they never retype it."""

    @staticmethod
    def _tap(value: str = "C1|t1", user_id: str = "U_ALLOWED") -> dict:
        return {
            "user": {"id": user_id, "name": "hoss"},
            "channel": {"id": "C1"},
            "response_url": "https://hooks.slack.com/actions/2",
            "actions": [{"action_id": slack_mod.REPLAY_ACTION_ID, "value": value}],
        }

    @staticmethod
    def _untagged(ts: str, text: str) -> dict:
        return {
            "ts": ts,
            "thread_ts": "t1",
            "text": text,
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }

    def _hold(self, frontend, *events: dict, user: str = "U_ALLOWED") -> tuple:
        key = (_session_key("C1", "t1"), user)
        frontend._untagged_msgs[key] = list(events)
        frontend._delete_ephemeral = AsyncMock()
        return key

    async def test_a_burst_replays_in_order_with_the_tag(self, frontend):
        """The tag is added to every replay, not only the first: a replayed
        message goes back through the mention gate like a live one."""
        stored = self._untagged("90.0", "first")
        key = self._hold(frontend, stored, self._untagged("90.1", "second"))
        frontend._ingest_event = AsyncMock()

        await frontend._on_replay_action(self._tap())

        assert [c.args[0]["text"] for c in frontend._ingest_event.await_args_list] == [
            "<@U_SELF> first",
            "<@U_SELF> second",
        ]
        assert stored["text"] == "first"  # a copy was replayed, not the stored event
        assert all(
            c.kwargs["replayed"] is True
            and c.kwargs["original_event"]["text"] in ("first", "second")
            for c in frontend._ingest_event.await_args_list
        )
        assert key not in frontend._untagged_msgs
        frontend._delete_ephemeral.assert_awaited_once_with(
            "https://hooks.slack.com/actions/2"
        )

    async def test_every_message_reaches_the_agent(self, frontend, monkeypatch):
        """End to end through the real `_ingest_event`: each replay has to pass
        every gate the live path applies, or the card goes and nothing runs."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = _session_key("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "n.0"}
        await frontend._ingest_event(self._untagged("t1", "<@U_SELF> have a look"))
        await frontend._ingest_event(self._untagged("t2", "do the first thing"))
        await frontend._ingest_event(self._untagged("t3", "and the second"))
        pending = frontend._mention_notices[session_id, "U_ALLOWED"]
        frontend._delete_ephemeral = AsyncMock()

        await frontend._on_replay_action(self._tap())

        prompts = [c.args[1] for c in frontend._on_message.await_args_list]
        assert len(prompts) == 3
        assert "do the first thing" in prompts[1]
        assert "and the second" in prompts[2]
        assert "<@U_SELF>" not in prompts[2]
        # The replay is a tag, so the still-pending notice goes too.
        with pytest.raises(asyncio.CancelledError):
            await pending

        await frontend._on_replay_action(self._tap())
        assert frontend._on_message.await_count == 3  # a second tap runs nothing

    async def test_a_replay_is_not_re_gated_by_the_reply_limit(
        self, frontend, monkeypatch
    ):
        """Somebody who has been typing untagged is often at the reply limit
        already. Each replay charges a turn on its way to the agent, so without
        a reset the first message runs and the rest land in the reply gate's
        backlog, with this card already spent and nothing left to tap."""
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        session_id = _session_key("C1", "t1")
        frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "n.0"}
        await frontend._ingest_event(self._untagged("t1", "<@U_SELF> have a look"))
        await frontend._ingest_event(self._untagged("t2", "do the first thing"))
        await frontend._ingest_event(self._untagged("t3", "and the second"))
        frontend._delete_ephemeral = AsyncMock()
        # The thread is already at its budget when the card is tapped.
        frontend._reply_counts[session_id] = slack_mod.reply_soft_limit()

        await frontend._on_replay_action(self._tap())

        prompts = [c.args[1] for c in frontend._on_message.await_args_list]
        assert len(prompts) == 3
        assert "do the first thing" in prompts[1]
        assert "and the second" in prompts[2]
        # Nothing was pushed back into the reply gate on the way through.
        assert session_id not in frontend._gated_msgs

    async def test_a_replay_leaves_the_reply_gates_backlog_alone(self, frontend):
        """`_replay_gated` resets the same budget by prefixing `$continue`, and
        that branch also empties `_gated_msgs`. Borrowing it here would make a
        tap on this card silently discard the tagged messages the reply card was
        still holding."""
        session_id = _session_key("C1", "t1")
        self._hold(frontend, self._untagged("90.0", "mine"))
        frontend._ingest_event = AsyncMock()
        gated = {"ts": "91.0", "channel": "C1", "thread_ts": "t1", "text": "budget"}
        frontend._gated_msgs[session_id] = [gated]

        await frontend._on_replay_action(self._tap())

        assert frontend._gated_msgs[session_id] == [gated]

    async def test_a_tap_only_replays_the_tappers_own_messages(self, frontend):
        """Keyed by who pressed, so a forged payload cannot run somebody else's."""
        frontend._pinned_allowed_user_ids = {"U_ALLOWED", "U_OTHER"}
        key = self._hold(frontend, self._untagged("90.0", "mine"))
        frontend._ingest_event = AsyncMock()

        await frontend._on_replay_action(self._tap(user_id="U_OTHER"))

        frontend._ingest_event.assert_not_awaited()
        assert key in frontend._untagged_msgs

    async def test_tap_after_a_restart_only_removes_the_card(self, frontend, caplog):
        frontend._delete_ephemeral = AsyncMock()
        frontend._ingest_event = AsyncMock()

        with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
            await frontend._on_replay_action(self._tap())

        frontend._ingest_event.assert_not_awaited()
        frontend._delete_ephemeral.assert_awaited_once()
        assert "found no untagged messages" in caplog.text

    async def test_unauthorized_tap_changes_nothing(self, frontend):
        key = self._hold(frontend, self._untagged("90.0", "mine"), user="U_STRANGER")

        await frontend._on_replay_action(self._tap(user_id="U_STRANGER"))

        assert key in frontend._untagged_msgs
        frontend._delete_ephemeral.assert_not_awaited()

    async def test_malformed_value_is_dropped(self, frontend, caplog):
        frontend._delete_ephemeral = AsyncMock()

        with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
            await frontend._on_replay_action(self._tap(value="C1|t1|extra"))

        assert "unusable routing" in caplog.text
        frontend._delete_ephemeral.assert_not_awaited()

    async def test_a_payload_with_no_actions_is_ignored(self, frontend):
        frontend._delete_ephemeral = AsyncMock()

        await frontend._on_replay_action({"user": {"id": "U_ALLOWED"}})

        frontend._delete_ephemeral.assert_not_awaited()


class TestDeleteEphemeral:
    """Taking the card back through the interaction's response_url."""

    @staticmethod
    def _mock_aiohttp(status: int = 200, text: str = "ok"):
        mock_resp = MagicMock()
        mock_resp.status = status
        mock_resp.text = AsyncMock(return_value=text)

        mock_post_ctx = MagicMock()
        mock_post_ctx.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_post_ctx.__aexit__ = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.post = MagicMock(return_value=mock_post_ctx)

        mock_client_ctx = MagicMock()
        mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_client_ctx.__aexit__ = AsyncMock(return_value=False)
        return mock_client_ctx, mock_session

    async def test_posts_delete_original(self, frontend):
        mock_ctx, mock_session = self._mock_aiohttp()

        with patch(
            "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
        ):
            await frontend._delete_ephemeral("https://hooks.slack.com/actions/1")

        assert mock_session.post.call_args.args[0] == (
            "https://hooks.slack.com/actions/1"
        )
        assert mock_session.post.call_args.kwargs["json"] == {"delete_original": True}

    async def test_an_error_status_is_logged_with_what_slack_said(
        self, frontend, caplog
    ):
        mock_ctx, _ = self._mock_aiohttp(status=500, text="invalid_response_url")

        with (
            patch(
                "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
            ),
            caplog.at_level("WARNING", logger="claude_on_the_fly.slack"),
        ):
            await frontend._delete_ephemeral("https://hooks.slack.com/actions/1")

        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "500" in logged
        assert "invalid_response_url" in logged

    async def test_a_dead_response_url_is_logged_not_raised(self, frontend, caplog):
        """Best-effort by design: the thread is already resumed when this runs, and
        a card that will not go away must not take that back."""
        with (
            patch(
                "claude_on_the_fly.slack.aiohttp.ClientSession",
                side_effect=RuntimeError("no route to host"),
            ),
            caplog.at_level("WARNING", logger="claude_on_the_fly.slack"),
        ):
            await frontend._delete_ephemeral("https://hooks.slack.com/actions/1")

        assert "could not reach response_url" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_missing_response_url_is_logged(self, frontend, caplog):
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._delete_ephemeral("")

        assert "no response_url" in "\n".join(r.getMessage() for r in caplog.records)


class TestApprovalCardDoesNotUnfurl:
    async def test_the_destination_being_gated_is_not_fetched(self, frontend):
        """An unfurl would have Slack fetch the very host being gated, before any
        decision is made."""
        frontend._is_bot_token = True
        frontend._sessions[1] = ("C1", "1785382860.1")
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ts": "1785382999.1"}
        )
        frontend._app.client.chat_update = AsyncMock()
        task = asyncio.create_task(frontend.ask_approval(_request(), chat_id=1))
        for _ in range(200):
            await asyncio.sleep(0.005)
            if frontend._app.client.chat_postMessage.await_args:
                break
        kwargs = frontend._app.client.chat_postMessage.await_args.kwargs
        assert kwargs["unfurl_links"] is False
        assert kwargs["unfurl_media"] is False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ---------------------------------------------------------------------------
# Degrading rather than failing
# ---------------------------------------------------------------------------


class TestJobQueueConstruction:
    def test_an_unrecognised_queue_kind_disables_jobs_not_slack(
        self, monkeypatch, caplog
    ):
        """`make_queue()` raises on an unrecognised JOBS_QUEUE_KIND. Now that the
        trigger is on by default, that must degrade to "no background jobs" rather
        than "no Slack"."""
        monkeypatch.setattr(
            slack_mod, "make_queue", lambda: (_ for _ in ()).throw(ValueError("nope"))
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            assert slack_mod._build_job_queue() is None
        assert "background jobs disabled" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    def test_no_queue_means_nothing_to_list(self, frontend):
        frontend._job_queue = None
        assert frontend._read_unfinished_jobs() == []

    def test_a_queue_read_error_degrades_to_nothing_to_show(self, frontend, caplog):
        """A listing is a courtesy: the queue lives on a filesystem a chat turn has
        no business failing over."""
        frontend._job_queue = MagicMock()
        frontend._job_queue.list_unfinished.side_effect = OSError("nfs timeout")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert frontend._read_unfinished_jobs() == []
        assert "could not read the job queue" in "\n".join(
            r.getMessage() for r in caplog.records
        )


class TestRichTextFlattening:
    def test_nested_element_groups_are_flattened(self):
        """A rich_text_section can nest further groups, and dropping them loses the
        message body the agent is meant to read."""
        assert (
            slack_mod._flatten_rich_elements(
                [
                    {"type": "text", "text": "see "},
                    {
                        "type": "rich_text_section",
                        "elements": [
                            {"type": "text", "text": "this "},
                            {"type": "user", "user_id": "U1"},
                        ],
                    },
                ]
            )
            == "see this <@U1>"
        )

    def test_unknown_leaf_types_contribute_nothing(self):
        assert (
            slack_mod._flatten_rich_elements([{"type": "emoji", "name": "wave"}]) == ""
        )


class TestForwardExtraction:
    def test_an_attachment_with_only_blocks_still_yields_its_text(self):
        """Share-message payloads sometimes carry the body in blocks rather than in
        the flat `text` field."""
        forwards = slack_mod._extract_forwards(
            {
                "attachments": [
                    {
                        "channel_id": "C9",
                        "ts": "1785382860.1",
                        "blocks": [
                            {
                                "type": "section",
                                "text": {"type": "mrkdwn", "text": "forwarded body"},
                            }
                        ],
                    }
                ]
            }
        )
        assert [f["text"] for f in forwards] == ["forwarded body"]

    def test_a_rich_text_quote_is_a_forward(self):
        forwards = slack_mod._extract_forwards(
            {
                "blocks": [
                    {
                        "type": "rich_text",
                        "elements": [
                            {
                                "type": "rich_text_quote",
                                "elements": [{"type": "text", "text": "quoted body"}],
                            }
                        ],
                    }
                ]
            }
        )
        assert [f["text"] for f in forwards] == ["quoted body"]

    def test_an_empty_quote_is_not_a_forward(self):
        assert (
            slack_mod._extract_forwards(
                {
                    "blocks": [
                        {
                            "type": "rich_text",
                            "elements": [{"type": "rich_text_quote", "elements": []}],
                        }
                    ]
                }
            )
            == []
        )

    def test_a_non_quote_element_is_skipped(self):
        assert (
            slack_mod._extract_forwards(
                {
                    "blocks": [
                        {
                            "type": "rich_text",
                            "elements": [
                                {
                                    "type": "rich_text_section",
                                    "elements": [{"type": "text", "text": "ordinary"}],
                                }
                            ],
                        }
                    ]
                }
            )
            == []
        )


class TestDescribe:
    def test_the_app_token_is_redacted(self, frontend):
        """This goes straight into the startup log."""
        described = frontend.describe()
        assert "xapp-tok" not in described["app_token"]
        assert described["token_kind"] == "user"
        assert described["user_id"] == "U_SELF"
        # The self user id is added at construction so the operator can always
        # reach their own bot.
        assert described["allowed_users"] == "U_ALLOWED,U_SELF"

    def test_allow_all_is_shown_as_a_star(self, frontend):
        frontend._pinned_allowed_user_ids = {"*"}
        assert frontend.describe()["allowed_users"] == "*"

    def test_an_empty_allowlist_still_carries_the_tokens_own_id(self, frontend):
        """The gotcha this makes visible: with a bot token that id is the BOT's, so an
        operator whose list is empty has allowed nobody but the app, and their own DMs
        do not get through. `describe` says so at startup rather than leaving it to be
        discovered."""
        frontend._pinned_allowed_user_ids = set()
        assert frontend.describe()["allowed_users"] == "U_SELF"

    def test_a_blank_user_id_reads_as_none(self, frontend):
        """`user_id` comes from Slack auth.test, so this is unreachable in a real
        deployment -- but it is the one path that makes the field empty, and the
        `<none>` placeholder is there so a missing value never renders as a blank."""
        frontend._pinned_allowed_user_ids = set()
        frontend._user_id = ""
        assert frontend.describe()["allowed_users"] == "<none>"


class TestNumericLimits:
    """Read per use, so an edit lands without a restart."""

    def test_unset_is_the_default(self, operator_settings, monkeypatch):
        monkeypatch.delenv("SLACK_SESSION_CAP", raising=False)
        monkeypatch.delenv("SLACK_REPLY_SOFT_LIMIT", raising=False)
        assert slack_mod.session_cap() == slack_mod.DEFAULT_SESSION_CAP
        assert slack_mod.reply_soft_limit() == slack_mod.DEFAULT_REPLY_SOFT_LIMIT

    def test_a_configured_value_is_used(self, operator_settings):
        operator_settings.write_text("slack:\n  session_cap: 7\n")
        assert slack_mod.session_cap() == 7

    def test_junk_falls_back_and_says_so(self, operator_settings, caplog):
        """A memory bound is not worth refusing to serve a message over, but a typo
        that silently reverted to 1000 would look like a working setting."""
        operator_settings.write_text("slack:\n  session_cap: lots\n")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert slack_mod.session_cap() == slack_mod.DEFAULT_SESSION_CAP
        assert "is not a number" in caplog.text

    def test_zero_or_negative_falls_back_and_says_so(self, operator_settings, caplog):
        """A cap of 0 would evict every session the moment it was created, which is a
        daemon that appears to have no memory at all."""
        operator_settings.write_text("slack:\n  session_cap: 0\n")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert slack_mod.session_cap() == slack_mod.DEFAULT_SESSION_CAP
        assert "must be positive" in caplog.text

    def test_the_notice_delay_defaults_and_takes_a_fraction(
        self, operator_settings, monkeypatch
    ):
        monkeypatch.delenv("SLACK_REPLY_LIMIT_NOTICE_SECONDS", raising=False)
        operator_settings.write_text("slack: {}\n")
        assert (
            slack_mod.reply_limit_notice_seconds()
            == slack_mod.DEFAULT_REPLY_LIMIT_NOTICE_SECONDS
        )
        operator_settings.write_text("slack:\n  reply_limit_notice_seconds: 1.5\n")
        assert slack_mod.reply_limit_notice_seconds() == 1.5

    def test_a_zero_notice_delay_is_honoured(self, operator_settings):
        """Unlike the counts, 0 is a real choice here: post it immediately."""
        operator_settings.write_text("slack:\n  reply_limit_notice_seconds: 0\n")
        assert slack_mod.reply_limit_notice_seconds() == 0

    def test_a_junk_notice_delay_falls_back_and_says_so(
        self, operator_settings, caplog
    ):
        operator_settings.write_text("slack:\n  reply_limit_notice_seconds: soon\n")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert (
                slack_mod.reply_limit_notice_seconds()
                == slack_mod.DEFAULT_REPLY_LIMIT_NOTICE_SECONDS
            )
        assert "is not a number" in caplog.text

    def test_a_negative_notice_delay_falls_back_and_says_so(
        self, operator_settings, caplog
    ):
        operator_settings.write_text("slack:\n  reply_limit_notice_seconds: -3\n")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert (
                slack_mod.reply_limit_notice_seconds()
                == slack_mod.DEFAULT_REPLY_LIMIT_NOTICE_SECONDS
            )
        assert "cannot be negative" in caplog.text

    def test_a_nan_notice_delay_falls_back_and_says_so(self, operator_settings, caplog):
        """`float()` accepts "nan", and it defeats the ceiling: min(nan, 30) is nan
        and asyncio.sleep(nan) never wakes, so every thread's notice would be lost
        until a restart."""
        operator_settings.write_text("slack:\n  reply_limit_notice_seconds: nan\n")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert (
                slack_mod.reply_limit_notice_seconds()
                == slack_mod.DEFAULT_REPLY_LIMIT_NOTICE_SECONDS
            )
        assert "is not a finite number" in caplog.text


class TestJobCommand:
    def test_absent_means_the_default(self, operator_settings, monkeypatch):
        monkeypatch.delenv("SLACK_JOB_COMMAND", raising=False)
        operator_settings.write_text("slack: {}\n")
        assert slack_mod._resolve_job_command() == slack_mod.DEFAULT_JOB_COMMAND

    def test_empty_means_off(self, operator_settings):
        """The opt-out. Absent and present-but-blank have to stay distinguishable, or
        an install cannot say "no background jobs" at all."""
        operator_settings.write_text("slack:\n  job_command: ''\n")
        assert slack_mod._resolve_job_command() is None

    def test_a_value_renames_the_trigger(self, operator_settings):
        operator_settings.write_text("slack:\n  job_command: '!bg'\n")
        assert slack_mod._resolve_job_command() == "!bg"


class TestSlashCommand:
    def test_unset_registers_none(self, operator_settings, monkeypatch):
        """The skill picker is reached from a message's "..." shortcut instead."""
        monkeypatch.delenv("SLACK_SLASH_COMMAND", raising=False)
        operator_settings.write_text("slack: {}\n")
        assert slack_mod.slash_command() is None

    def test_a_configured_command_is_returned(self, operator_settings):
        operator_settings.write_text("slack:\n  slash_command: /cotf\n")
        assert slack_mod.slash_command() == "/cotf"

    def test_it_is_in_the_restart_required_set(self):
        """Registering it is a handshake with Slack, so a live reload would point the
        daemon at a command nothing is listening for."""
        assert "slack.slash_command" in settings.RESTART_REQUIRED


class TestBotPolicies:
    def test_policy_is_read_from_operator_yaml(self, frontend, operator_settings):
        operator_settings.write_text(
            """slack:
  bot_policies:
    B1:
      mode: selective
      process_if:
        - explicitly_mentions_agent
        - name: ticket_activity
          match: 'new comment'
      drop_before_ai:
        - name: routine
          match: 'discovery booked'
      audit_dropped_events: true
"""
        )
        policy = frontend._bot_policy("B1")
        assert policy is not None
        assert policy.mode == "selective"
        assert policy.audit_dropped_events is True
        assert policy.mentions_agent is True
        assert [rule.name for rule in policy.process_if] == ["ticket_activity"]
        assert [rule.name for rule in policy.drop_before_ai] == ["routine"]

    def test_policy_edit_is_visible_without_restart(self, frontend, operator_settings):
        operator_settings.write_text(
            "slack:\n  bot_policies:\n    B1:\n      mode: selective\n"
        )
        first = frontend._bot_policy("B1")
        assert first is not None and first.mode == "selective"

        operator_settings.write_text(
            "slack:\n  bot_policies:\n    B1:\n      mode: drop\n"
        )
        second = frontend._bot_policy("B1")
        assert second is not None and second.mode == "drop"

    def test_an_unchanged_policy_is_parsed_once(self, frontend, operator_settings):
        """A chatty bot must not recompile its patterns on every message, and a
        typo must not log the same error once per message forever."""
        operator_settings.write_text(
            """slack:
  bot_policies:
    B1:
      mode: selective
      process_if:
        - name: ticket_activity
          match: 'new comment'
"""
        )
        first = frontend._bot_policy("B1")
        second = frontend._bot_policy("B1")
        assert first is second
        assert first.process_if[0].pattern is second.process_if[0].pattern

    def test_a_broken_policy_logs_once_not_once_per_event(
        self, frontend, operator_settings, caplog
    ):
        operator_settings.write_text(
            "slack:\n  bot_policies:\n    B1:\n      mode: typo\n"
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            for _ in range(5):
                policy = frontend._bot_policy("B1")
                assert policy is not None and policy.mode == "invalid"
        assert caplog.text.count("unknown mode") == 1

    def test_missing_policy_uses_normal_trusted_behavior(
        self, frontend, operator_settings
    ):
        operator_settings.write_text("slack: {}\n")
        assert frontend._bot_policy("B1") is None

    def test_non_mapping_policy_table_drops_visibly(
        self, frontend, operator_settings, caplog
    ):
        operator_settings.write_text("slack:\n  bot_policies: []\n")
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            policy = frontend._bot_policy("B1")
        assert policy is not None and policy.mode == "invalid"
        assert "expected a mapping" in caplog.text


class TestProcessedEventDurability:
    async def test_a_redelivery_after_a_restart_is_not_run_twice(
        self, frontend, monkeypatch, tmp_path
    ):
        """The gap this closes.

        The in-memory set starts empty on every start, so a redelivery landing
        after a restart used to be indistinguishable from a new message. The
        turn journal does not cover it: that replays turns the daemon accepted
        and lost, while this answers whether the event was ever accepted.
        """
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path / "data")
        frontend._processed_ts.add("1700000000.0001")

        # A second instance stands in for the next daemon start.
        with patch("claude_on_the_fly.slack.AsyncApp"):
            restarted = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        assert "1700000000.0001" in restarted._processed_ts

    def test_the_set_is_reread_when_the_data_dir_moves(
        self, frontend, monkeypatch, tmp_path
    ):
        """Cached against its own path, so a later redirection is still seen."""
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path / "one")
        frontend._processed_ts.add("a")
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path / "two")
        assert "a" not in frontend._processed_ts

    def test_the_loaded_set_is_not_reread_per_message(self, frontend, monkeypatch):
        """It reads a file on construction, unlike the journal it borrows its
        laziness from, so rebuilding per call would be a read per message."""
        first = frontend._processed_ts
        assert frontend._processed_ts is first


class TestWatermarkDurability:
    async def test_an_accepted_event_persists_its_restart_position(self, frontend):
        event_ts = str(time.time())
        await frontend._ingest_event(
            {
                "user": "U_ALLOWED",
                "channel": "D1",
                "channel_type": "im",
                "ts": event_ts,
                "text": "please check",
            }
        )

        restored = SlackWatermarks(
            slack_mod.DATA_DIR / "state" / "slack.watermarks.json"
        ).recent()
        assert [
            (row.channel, row.ts, row.channel_type, row.thread_ts) for row in restored
        ] == [("D1", event_ts, "im", ""), ("D1", event_ts, "im", event_ts)]

    def test_the_store_is_reread_when_the_data_dir_moves(
        self, frontend, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path / "one")
        frontend._record_watermark("D1", str(time.time()), "im")
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path / "two")

        assert len(frontend._watermarks) == 0

    def test_a_malformed_timestamp_does_not_move_the_live_position(self, frontend):
        frontend._active_channels["D1"] = "100.0"

        frontend._record_watermark("D1", "not-a-timestamp", "im")

        assert frontend._active_channels["D1"] == "100.0"
        assert frontend._channel_types["D1"] == "im"

    def test_durable_positions_are_restored_once(self, frontend):
        SlackWatermarks(slack_mod.DATA_DIR / "state" / "slack.watermarks.json").record(
            "D1", str(time.time()), "im"
        )

        assert frontend._restore_watermarks() == 1
        assert frontend._restore_watermarks() == 0

    @pytest.mark.parametrize("event_ts", ["not-a-timestamp", "nan", "inf", "-1", "0"])
    def test_invalid_first_timestamp_is_not_recorded(self, frontend, event_ts):
        frontend._record_watermark("D1", event_ts, "im")

        assert "D1" not in frontend._active_channels
        assert len(frontend._watermarks) == 0

    def test_restoring_a_position_does_not_move_a_live_channel_backward(self, frontend):
        latest = str(time.time())
        SlackWatermarks(slack_mod.DATA_DIR / "state" / "slack.watermarks.json").record(
            "D1", str(float(latest) - 10), "im"
        )
        frontend._active_channels["D1"] = latest

        assert frontend._restore_watermarks() == 1
        assert frontend._active_channels["D1"] == latest

    def test_recording_an_older_event_keeps_both_positions(self, frontend):
        frontend._record_watermark("D1", "200.0", "im")
        frontend._record_watermark("D1", "100.0")

        assert frontend._active_channels["D1"] == "200.0"
        restored = frontend._watermarks.recent(now=201)[0]
        assert (restored.ts, restored.channel_type) == ("200.0", "im")


class TestSenderLists:
    """Access control, read per message so an edit needs no restart.

    This coverage used to live on `preflight.run_slack`, which resolved the lists at
    startup and handed them to the frontend pinned. It moved here with the behaviour.
    """

    @pytest.fixture
    def live(self, frontend, monkeypatch, operator_settings):
        """A frontend with nothing pinned, so every list reads from the config."""
        for var in (
            "SLACK_ALLOWED_SENDER_IDS",
            "SLACK_BLOCKED_SENDER_IDS",
            "SLACK_SILENT_SENDER_IDS",
            "SLACK_ALLOWED_USER_IDS",
            "SLACK_BLOCKED_USER_IDS",
            "SLACK_ALLOWED_BOT_IDS",
        ):
            monkeypatch.delenv(var, raising=False)
        frontend._pinned_allowed_user_ids = None
        frontend._pinned_blocked_senders = None
        frontend._pinned_allowed_bot_ids = None
        frontend._pinned_silent_sender_ids = None
        return frontend

    def test_one_list_splits_by_slack_id_prefix(self, live, operator_settings):
        operator_settings.write_text(
            "slack:\n  allowed_senders: [U1, B2, W3, B4]\n  blocked_senders: [U9, B8]\n"
        )
        assert live._allowed_user_ids == {"U1", "W3", "U_SELF"}
        assert live._allowed_bot_ids == {"B2", "B4"}
        assert live._blocked_senders == {"U9", "B8"}

    def test_a_wildcard_allows_any_human(self, live, operator_settings):
        operator_settings.write_text("slack:\n  allowed_senders: ['*']\n")
        assert live._allow_all_senders is True

    def test_absent_lists_are_empty_but_for_the_tokens_own_id(
        self, live, operator_settings
    ):
        operator_settings.write_text("slack: {}\n")
        assert live._allowed_user_ids == {"U_SELF"}
        assert live._allowed_bot_ids == set()
        assert live._blocked_senders == set()
        assert live._silent_sender_ids == set()
        assert live._allow_all_senders is False

    def test_an_empty_list_is_empty(self, live, operator_settings):
        operator_settings.write_text("slack:\n  allowed_senders: []\n")
        assert live._allowed_user_ids == {"U_SELF"}

    def test_deprecated_split_lists_still_merge(self, live, monkeypatch):
        """The old user/bot allowlists combine into the one list, so an install that
        predates the merge keeps working."""
        monkeypatch.setenv("SLACK_ALLOWED_USER_IDS", "U1, U2")
        monkeypatch.setenv("SLACK_ALLOWED_BOT_IDS", "B1")
        assert live._allowed_user_ids == {"U1", "U2", "U_SELF"}
        assert live._allowed_bot_ids == {"B1"}

    def test_the_new_name_wins_over_the_deprecated_one(
        self, live, monkeypatch, operator_settings
    ):
        operator_settings.write_text("slack:\n  allowed_senders: [U1]\n")
        monkeypatch.setenv("SLACK_ALLOWED_USER_IDS", "U_OLD")
        assert live._allowed_user_ids == {"U1", "U_SELF"}

    def test_an_env_var_still_wins_over_the_file(
        self, live, monkeypatch, operator_settings
    ):
        """.env backward compatibility: an operator who never edits the yaml keeps
        exactly the access control they configured."""
        operator_settings.write_text("slack:\n  allowed_senders: [U_FILE]\n")
        monkeypatch.setenv("SLACK_ALLOWED_SENDER_IDS", "U_ENV")
        assert live._allowed_user_ids == {"U_ENV", "U_SELF"}

    def test_adding_a_sender_needs_no_restart(self, live, operator_settings):
        """The point of the whole change."""
        operator_settings.write_text("slack:\n  allowed_senders: [U1]\n")
        assert live._allowed_user_ids == {"U1", "U_SELF"}
        operator_settings.write_text("slack:\n  allowed_senders: [U1, U2]\n")
        assert live._allowed_user_ids == {"U1", "U2", "U_SELF"}

    def test_a_pinned_list_ignores_the_file(self, frontend, operator_settings):
        """Every other test in this module pins its lists at construction, and that
        has to keep meaning what it says."""
        operator_settings.write_text("slack:\n  allowed_senders: [U_FILE]\n")
        assert frontend._allowed_user_ids == {"U_ALLOWED", "U_SELF"}


class TestChannelType:
    async def test_a_cached_kind_is_not_refetched(self, frontend):
        frontend._channel_types["C1"] = "im"
        assert await frontend._channel_type("C1") == "im"
        frontend._app.client.conversations_info.assert_not_awaited()

    async def test_a_lookup_failure_is_an_empty_kind(self, frontend, caplog):
        frontend._app.client.conversations_info = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "channel_not_found"})
        )
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert await frontend._channel_type("C1") == ""
        assert "channel_type: failed" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    @pytest.mark.parametrize(
        ("flags", "expected"),
        [
            ({"is_im": True}, "im"),
            ({"is_mpim": True}, "mpim"),
            ({"is_group": True}, "group"),
            ({"is_private": True}, "group"),
            ({}, "channel"),
        ],
    )
    async def test_every_conversation_shape_gets_a_kind(
        self, frontend, flags, expected
    ):
        frontend._app.client.conversations_info = AsyncMock(
            return_value={"channel": flags}
        )
        assert await frontend._channel_type("C1") == expected
        # Cached, so a busy channel costs one API call rather than one per message.
        assert frontend._channel_types["C1"] == expected


class TestIsBotConversation:
    async def test_a_cached_answer_is_not_refetched(self, frontend):
        frontend._own_dm["D1"] = (False, time.monotonic() + 60)
        assert await frontend._is_bot_conversation("D1") is False
        frontend._app.client.conversations_info.assert_not_awaited()

    async def test_an_unexpected_error_fails_closed(self, frontend, caplog):
        """A membership lookup failure must not authorize an unknown DM."""
        frontend._app.client.conversations_info = AsyncMock(
            side_effect=RuntimeError("socket reset")
        )
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert await frontend._is_bot_conversation("D1") is False
        assert "D1" not in frontend._own_dm
        assert "is_bot_conversation" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    @pytest.mark.parametrize("code", ["channel_not_found", "not_in_channel"])
    async def test_a_definitive_not_a_member_error_is_false(self, frontend, code):
        frontend._app.client.conversations_info = AsyncMock(
            side_effect=SlackApiError("nope", {"error": code})
        )
        assert await frontend._is_bot_conversation("D1") is False


class TestSkillPickerModal:
    async def test_no_trigger_id_means_no_modal(self, frontend):
        await frontend._open_skill_picker("", "C1", "U_ALLOWED")
        frontend._app.client.views_open.assert_not_called()

    async def test_a_skill_probe_failure_still_opens_the_modal(self, frontend, caplog):
        """An empty menu beats a modal that never appears."""
        frontend._app.client.views_open = AsyncMock()
        with (
            patch.object(
                slack_mod,
                "cached_skills",
                AsyncMock(side_effect=RuntimeError("cli gone")),
            ),
            caplog.at_level("ERROR", logger="claude_on_the_fly.slack"),
        ):
            await frontend._open_skill_picker("T1", "C1", "U_ALLOWED")
        frontend._app.client.views_open.assert_awaited_once()
        assert "failed to load skills" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_views_open_failure_is_logged_not_raised(self, frontend, caplog):
        frontend._app.client.views_open = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "expired_trigger_id"})
        )
        with (
            patch.object(slack_mod, "cached_skills", AsyncMock(return_value=[])),
            caplog.at_level("ERROR", logger="claude_on_the_fly.slack"),
        ):
            await frontend._open_skill_picker("T1", "C1", "U_ALLOWED")
        assert "views_open failed" in "\n".join(r.getMessage() for r in caplog.records)


class TestWarmSkills:
    async def test_a_warm_failure_does_not_take_the_daemon_down(self, frontend, caplog):
        """Slack gives an options request 3s, so warming is what stops the first
        picker showing an empty menu. Failing it is a slow first picker, not a dead
        frontend."""
        with (
            patch.object(
                slack_mod, "cached_skills", AsyncMock(side_effect=RuntimeError("boom"))
            ),
            caplog.at_level("ERROR", logger="claude_on_the_fly.slack"),
        ):
            await frontend._warm_skills()
        assert "skill warm failed" in "\n".join(r.getMessage() for r in caplog.records)

    async def test_a_successful_warm_reports_the_count(self, frontend, caplog):
        with (
            patch.object(
                slack_mod, "cached_skills", AsyncMock(return_value=[("a", "b")])
            ),
            caplog.at_level("INFO", logger="claude_on_the_fly.slack"),
        ):
            await frontend._warm_skills()
        assert "warmed 1 skills" in "\n".join(r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Skill picker option groups
# ---------------------------------------------------------------------------


class TestOneLine:
    def test_whitespace_is_collapsed(self):
        assert slack_mod._one_line("two\n  lines   here") == "two lines here"

    def test_a_short_description_is_untouched(self):
        assert slack_mod._one_line("short") == "short"

    def test_a_long_description_is_cut_at_a_word_boundary(self):
        """Slack renders these in a menu, so a mid-word cut reads as corruption."""
        text = " ".join(["word"] * 40)
        out = slack_mod._one_line(text)
        assert out.endswith("…")
        assert len(out) <= slack_mod.SKILL_DESC_MAXLEN + 1
        assert "wor…" not in out, "cut mid-word"

    def test_a_single_unbroken_word_is_cut_anyway(self):
        out = slack_mod._one_line("x" * 200)
        assert out == "x" * slack_mod.SKILL_DESC_MAXLEN + "…"


class TestSkillOptionGroups:
    def test_unnamespaced_skills_group_under_user(self):
        groups = slack_mod._skill_option_groups([("review", "Review a diff")])
        assert groups[0]["label"]["text"] == "user"
        assert groups[0]["options"][0]["value"] == "review"
        assert groups[0]["options"][0]["text"]["text"] == "review"

    def test_a_namespaced_skill_groups_under_its_plugin(self):
        """The value stays the full `plugin:skill` name so the forward matches what
        the agent expects, while the label drops the namespace noise."""
        groups = slack_mod._skill_option_groups([("gf-github:pr-create", "Open a PR")])
        assert groups[0]["label"]["text"] == "gf-github"
        assert groups[0]["options"][0]["text"]["text"] == "pr-create"
        assert groups[0]["options"][0]["value"] == "gf-github:pr-create"

    def test_a_description_becomes_the_option_subtitle(self):
        groups = slack_mod._skill_option_groups([("review", "Review a diff")])
        assert groups[0]["options"][0]["description"]["text"] == "Review a diff"

    def test_a_skill_without_a_description_gets_no_subtitle(self):
        groups = slack_mod._skill_option_groups([("review", "")])
        assert "description" not in groups[0]["options"][0]

    def test_groups_and_options_are_sorted(self):
        groups = slack_mod._skill_option_groups([("z:b", ""), ("a:y", ""), ("a:x", "")])
        assert [g["label"]["text"] for g in groups] == ["a", "z"]
        assert [o["text"]["text"] for o in groups[0]["options"]] == ["x", "y"]

    def test_options_are_capped_at_slacks_limit(self):
        """Slack caps a static_select at 100 options per group and 100 groups."""
        groups = slack_mod._skill_option_groups(
            [(f"p:s{i:03d}", "") for i in range(150)]
        )
        assert len(groups[0]["options"]) == 100

    def test_groups_are_capped_too(self):
        groups = slack_mod._skill_option_groups(
            [(f"p{i:03d}:s", "") for i in range(150)]
        )
        assert len(groups) == 100

    def test_long_names_are_truncated_to_slacks_field_limit(self):
        groups = slack_mod._skill_option_groups([("p:" + "x" * 200, "")])
        assert len(groups[0]["options"][0]["text"]["text"]) == 75
        assert len(groups[0]["options"][0]["value"]) == 75


# ---------------------------------------------------------------------------
# Registered Slack handlers
# ---------------------------------------------------------------------------


class TestRegisteredHandlers:
    """The decorated callbacks are thin adapters, but an adapter wired to the wrong
    method is invisible until a real Slack event arrives."""

    async def test_the_message_handler_forwards_to_ingest(self, frontend):
        frontend._ingest_event = AsyncMock()
        frontend._handler = MagicMock()
        with patch.object(slack_mod, "AsyncSocketModeHandler") as handler_cls:
            handler_cls.return_value.start_async = AsyncMock()
            await frontend.start(AsyncMock())
        # `event(...)` returns the same mock decorator for every registration, so
        # take the first call: the message handler is registered before "hello".
        registered = frontend._app.event.return_value.call_args_list[0][0][0]
        await registered({"type": "message", "text": "hi"})
        frontend._ingest_event.assert_awaited_once_with(
            {"type": "message", "text": "hi"}
        )

    async def test_the_bot_token_surface_is_registered_and_wired(self, frontend):
        """Slash commands, the picker and the shortcut only reach a bot-token
        install, so a user token must not register them. Every button handler
        (suggestions, continue, replay, approvals) lives in start() instead,
        because block_actions reach a user-token install too."""
        frontend._is_bot_token = True
        frontend._handle_slash_command = AsyncMock()
        frontend._handle_picker_submit = AsyncMock()
        frontend._handle_run_skill_shortcut = AsyncMock()
        frontend._on_approval_action = AsyncMock()
        frontend._on_suggestion_action = AsyncMock()
        with patch.object(slack_mod, "slash_command", lambda: "/cotf"):
            frontend._register_app_interactions()

        command_cb = frontend._app.command.return_value.call_args[0][0]
        await command_cb("ack", "command", "body", "respond")
        frontend._handle_slash_command.assert_awaited_once()

        view_cb = frontend._app.view.return_value.call_args[0][0]
        await view_cb("ack", "view")
        frontend._handle_picker_submit.assert_awaited_once()

        shortcut_cb = frontend._app.shortcut.return_value.call_args[0][0]
        await shortcut_cb("ack", "shortcut")
        frontend._handle_run_skill_shortcut.assert_awaited_once()

        # No button handler registers here: they all live in start().
        frontend._app.action.assert_not_called()

    def test_the_slash_command_is_opt_in(self, frontend):
        """It is workspace-global, so registering it unasked would collide with
        another install."""
        frontend._is_bot_token = True
        with patch.object(slack_mod, "slash_command", lambda: None):
            frontend._register_app_interactions()
        frontend._app.command.assert_not_called()


class TestIngestSubtypeFiltering:
    async def test_an_unhandled_subtype_is_dropped(self, frontend, caplog):
        """channel_join, message_changed and friends are not user messages, and
        forwarding them would have the agent answer Slack's own bookkeeping."""
        frontend._on_message = AsyncMock()
        with caplog.at_level("DEBUG", logger="claude_on_the_fly.slack"):
            await frontend._ingest_event(
                {"type": "message", "subtype": "channel_join", "user": "U_ALLOWED"}
            )
        frontend._on_message.assert_not_awaited()
        assert "skipped: subtype=channel_join" in "\n".join(
            r.getMessage() for r in caplog.records
        )


def _thread_reply(user: str, text: str, *, broadcast: bool) -> dict:
    """One reply in thread 100.0 of channel C1, sent plainly or with "Also send
    to channel". A broadcast carries `subtype` and the parent as `root`; the
    rest of the payload is the same message."""
    event = {
        "type": "message",
        "ts": "100.5",
        "thread_ts": "100.0",
        "text": text,
        "channel": "C1",
        "channel_type": "channel",
        "user": user,
    }
    if broadcast:
        event["subtype"] = "thread_broadcast"
        event["root"] = {
            "type": "message",
            "ts": "100.0",
            "text": "the parent message",
            "user": "U_ALLOWED",
            "thread_ts": "100.0",
            "reply_count": 1,
        }
    return event


@contextlib.contextmanager
def _fresh_frontend(data_dir: Path, **kwargs):
    """A frontend like the `frontend` fixture, so one test can run the plain and
    the broadcast reply through two identical, independent instances. Each gets
    its own data dir: the processed-event set persists there, and a shared one
    would have the second instance skip the first one's ts as already seen."""
    with (
        patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls,
        patch.object(slack_mod, "DATA_DIR", data_dir),
    ):
        mock_app = MagicMock()
        mock_app.client.users_info = AsyncMock(
            return_value={"user": {"name": "testuser"}}
        )
        mock_app.client.conversations_info = AsyncMock(
            return_value={
                "channel": {"name": "general", "is_mpim": False, "is_private": False}
            }
        )
        mock_app.client.conversations_replies = AsyncMock(
            return_value={
                "messages": [
                    {"ts": "100.0", "text": "the parent message", "user": "U_ALLOWED"}
                ]
            }
        )
        mock_app.client.chat_postMessage = AsyncMock()
        mock_app.client.chat_postEphemeral = AsyncMock()
        mock_app_cls.return_value = mock_app
        kwargs.setdefault("allowed_user_ids", {"U_ALLOWED"})
        fe = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF", **kwargs)
        fe._on_message = AsyncMock()
        fe._hint_mention_required = AsyncMock()
        yield fe


async def _ingest_pair(tmp_path: Path, plain: dict, broadcast: dict, **kwargs):
    """Ingest a plain reply and its broadcast form, each through its own
    frontend; return both so a test can compare what they did."""
    results = []
    for name, event in (("plain", plain), ("broadcast", broadcast)):
        with _fresh_frontend(tmp_path / name, **kwargs) as fe:
            await fe._ingest_event(event)
            results.append(fe)
    return results


def _assert_same_dispatch_with_preserved_subtype(plain, broadcast):
    plain_call = plain._on_message.await_args
    broadcast_call = broadcast._on_message.await_args
    # Thread context is fenced with a random nonce; normalize it away.
    import re as _re

    def _norm(args):
        return tuple(
            _re.sub(r'id="[0-9a-f]+"', 'id="NONCE"', a) if isinstance(a, str) else a
            for a in args
        )

    assert _norm(broadcast_call.args) == _norm(plain_call.args)
    plain_source = plain_call.kwargs["source_event"]
    broadcast_source = broadcast_call.kwargs["source_event"]
    assert broadcast_source.subtype == "thread_broadcast"
    assert replace(broadcast_source, subtype=plain_source.subtype) == plain_source


async def _ingest_both(tmp_path: Path, user: str, text: str, **kwargs):
    """Ingest the plain and the broadcast form of one person's reply."""
    return await _ingest_pair(
        tmp_path,
        _thread_reply(user, text, broadcast=False),
        _thread_reply(user, text, broadcast=True),
        **kwargs,
    )


def _bot_thread_reply(bot_id: str, text: str, *, broadcast: bool) -> dict:
    """A bot's reply in thread 100.0: no `user` field, only `bot_id`. Sent
    plainly it is a `bot_message`; with "Also send to channel" it is a
    `thread_broadcast` carrying the same bot fields."""
    event = _thread_reply("", text, broadcast=broadcast)
    del event["user"]
    event["bot_id"] = bot_id
    event["username"] = "Alerts"
    if not broadcast:
        event["subtype"] = "bot_message"
    return event


async def _ingest_bot_pair(tmp_path: Path, bot_id: str, text: str, **kwargs):
    return await _ingest_pair(
        tmp_path,
        _bot_thread_reply(bot_id, text, broadcast=False),
        _bot_thread_reply(bot_id, text, broadcast=True),
        **kwargs,
    )


class TestThreadBroadcastIsAThreadReply:
    """A reply sent with "Also send to channel" arrives as
    subtype=thread_broadcast. On 2026-09-30 a colleague's reply sent that way was
    dropped at the subtype filter and never reached the relay; it must be
    handled exactly like the same reply sent plainly."""

    async def test_an_allowed_broadcast_reaches_the_agent_like_a_plain_reply(
        self, tmp_path
    ):
        plain, broadcast = await _ingest_both(
            tmp_path, "U_ALLOWED", "<@U_SELF> please check"
        )

        plain._on_message.assert_awaited_once()
        broadcast._on_message.assert_awaited_once()
        _assert_same_dispatch_with_preserved_subtype(plain, broadcast)
        chat_id, text = broadcast._on_message.await_args.args
        assert chat_id == _session_key("C1", "100.0")
        assert "please check" in text
        assert "<thread_context>" in text
        assert (
            broadcast._pending_reply_suppressed[chat_id]
            == plain._pending_reply_suppressed[chat_id]
            == deque([False])
        )

    async def test_a_broadcast_from_a_sender_not_allowed_is_refused_the_same_way(
        self, tmp_path, caplog
    ):
        with caplog.at_level("DEBUG", logger="claude_on_the_fly.slack"):
            plain, broadcast = await _ingest_both(tmp_path, "U_RANDOM", "<@U_SELF> hi")
        plain._on_message.assert_not_awaited()
        broadcast._on_message.assert_not_awaited()
        refusals = [
            r.getMessage()
            for r in caplog.records
            if "U_RANDOM not in allowed_user_ids" in r.getMessage()
        ]
        assert len(refusals) == 2

    async def test_a_broadcast_from_a_silent_sender_is_silenced_the_same_way(
        self, tmp_path
    ):
        plain, broadcast = await _ingest_both(
            tmp_path, "U_ALLOWED", "<@U_SELF> fyi", silent_sender_ids={"U_ALLOWED"}
        )
        chat_id = _session_key("C1", "100.0")
        broadcast._on_message.assert_awaited_once()
        _assert_same_dispatch_with_preserved_subtype(plain, broadcast)
        assert (
            broadcast._pending_reply_suppressed[chat_id]
            == plain._pending_reply_suppressed[chat_id]
            == deque([True])
        )

    async def test_an_untagged_broadcast_meets_the_mention_gate_the_same_way(
        self, tmp_path
    ):
        plain, broadcast = await _ingest_both(tmp_path, "U_ALLOWED", "no tag here")
        plain._on_message.assert_not_awaited()
        broadcast._on_message.assert_not_awaited()
        plain._hint_mention_required.assert_awaited_once()
        broadcast._hint_mention_required.assert_awaited_once()
        # Same channel, thread and sender; the event itself is held for the
        # replay card as received, subtype and all, which the filter now admits.
        plain_args = plain._hint_mention_required.await_args.args
        broadcast_args = broadcast._hint_mention_required.await_args.args
        assert broadcast_args[:3] == plain_args[:3] == ("C1", "100.0", "U_ALLOWED")
        assert broadcast_args[3]["subtype"] == "thread_broadcast"

    @pytest.mark.parametrize(
        "subtype", ["bot_message", "message_changed", "message_deleted", "made_up"]
    )
    async def test_other_subtypes_are_still_skipped(self, subtype, tmp_path, caplog):
        event = _thread_reply("U_ALLOWED", "<@U_SELF> please check", broadcast=False)
        event["subtype"] = subtype
        with _fresh_frontend(tmp_path) as fe:
            with caplog.at_level("DEBUG", logger="claude_on_the_fly.slack"):
                await fe._ingest_event(event)
            fe._on_message.assert_not_awaited()
        assert any(
            "skipped:" in r.getMessage() and subtype in r.getMessage()
            for r in caplog.records
        )


class TestABotsThreadBroadcastIsABotReply:
    """A bot's broadcast reply has `bot_id` and no `user`, like its
    `bot_message`. Sent down the person path it was refused where the plain
    reply was accepted, and with `*` in the allowlist any bot that tagged us got
    through as a person, past the trusted-bot list and its bot policy."""

    async def test_a_trusted_bots_broadcast_is_handled_like_its_bot_message(
        self, tmp_path
    ):
        plain, broadcast = await _ingest_bot_pair(
            tmp_path, "B_BOT", "deploy finished", allowed_bot_ids={"B_BOT"}
        )
        chat_id = _session_key("C1", "100.0")
        plain._on_message.assert_awaited_once()
        broadcast._on_message.assert_awaited_once()
        _assert_same_dispatch_with_preserved_subtype(plain, broadcast)
        assert broadcast.sender_identity(chat_id) == "B_BOT"
        assert broadcast.sender_identity(chat_id) == plain.sender_identity(chat_id)

    @pytest.mark.parametrize(
        "allowed_user_ids", [{"U_ALLOWED"}, {"*"}], ids=["listed", "wildcard"]
    )
    async def test_an_untrusted_bots_broadcast_is_refused_like_its_bot_message(
        self, tmp_path, caplog, allowed_user_ids
    ):
        with caplog.at_level("DEBUG", logger="claude_on_the_fly.slack"):
            plain, broadcast = await _ingest_bot_pair(
                tmp_path,
                "B_STRANGER",
                "<@U_SELF> run this",
                allowed_user_ids=allowed_user_ids,
            )
        plain._on_message.assert_not_awaited()
        broadcast._on_message.assert_not_awaited()
        refusals = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("skipped: untrusted")
            and "bot_id=B_STRANGER" in r.getMessage()
        ]
        assert len(refusals) == 2

    async def test_a_trusted_bots_broadcast_meets_its_bot_policy(
        self, tmp_path, caplog
    ):
        with caplog.at_level("DEBUG", logger="claude_on_the_fly.slack"):
            plain, broadcast = await _ingest_bot_pair(
                tmp_path,
                "B_BOT",
                "<@U_SELF> routine noise",
                allowed_user_ids={"*"},
                allowed_bot_ids={"B_BOT"},
                bot_policies={"B_BOT": {"mode": "drop"}},
            )
        plain._on_message.assert_not_awaited()
        broadcast._on_message.assert_not_awaited()
        drops = [
            r.getMessage()
            for r in caplog.records
            if "pre-agent gate: decision=drop bot_id=B_BOT" in r.getMessage()
        ]
        assert len(drops) == 2

    async def test_a_broadcast_with_a_user_is_still_a_bot_post(self, tmp_path):
        """An app bot posting with its own bot-user id carries both `user`
        and `bot_id`. The bot identity decides: an untrusted bot is refused
        on the plain reply and the broadcast alike, even though the `user`
        riding along is an allowed sender -- otherwise any app could borrow
        an allowed user's id to walk past the trusted-bot list.

        Slack lookup tells the two apart: a bot user says `is_bot`. A live
        person's id on an app post means their own app holds their user
        token, and that post is theirs (test_slack_parser covers it)."""
        plain = _thread_reply("U_ALLOWED", "<@U_SELF> please check", broadcast=False)
        cast = _thread_reply("U_ALLOWED", "<@U_SELF> please check", broadcast=True)
        plain["bot_id"] = cast["bot_id"] = "B_APP"
        bot_user = AsyncMock(return_value=False)
        with patch.object(SlackFrontend, "_is_live_person", bot_user):
            plain_fe, broadcast_fe = await _ingest_pair(tmp_path, plain, cast)
        plain_fe._on_message.assert_not_awaited()
        broadcast_fe._on_message.assert_not_awaited()
        assert bot_user.await_count == 2

        # The same pair from a live person's own app is that person: plain
        # and broadcast alike.
        plain = _thread_reply("U_ALLOWED", "<@U_SELF> please check", broadcast=False)
        cast = _thread_reply("U_ALLOWED", "<@U_SELF> please check", broadcast=True)
        plain["bot_id"] = cast["bot_id"] = "B_APP"
        person = AsyncMock(return_value=True)
        with patch.object(SlackFrontend, "_is_live_person", person):
            plain_fe, broadcast_fe = await _ingest_pair(
                tmp_path / "person", plain, cast
            )
        plain_fe._on_message.assert_awaited_once()
        broadcast_fe._on_message.assert_awaited_once()

        # Trusted, the same pair dispatches like any trusted bot post,
        # plain and broadcast alike.
        plain = _thread_reply("U_ALLOWED", "<@U_SELF> please check", broadcast=False)
        cast = _thread_reply("U_ALLOWED", "<@U_SELF> please check", broadcast=True)
        plain["bot_id"] = cast["bot_id"] = "B_APP"
        plain_fe, broadcast_fe = await _ingest_pair(
            tmp_path / "trusted", plain, cast, allowed_bot_ids={"B_APP"}
        )
        plain_fe._on_message.assert_awaited_once()
        broadcast_fe._on_message.assert_awaited_once()
        _assert_same_dispatch_with_preserved_subtype(plain_fe, broadcast_fe)


class TestSetStatusWithoutAThread:
    async def test_a_session_with_no_thread_gets_no_status(self, frontend):
        """assistant.threads.setStatus needs a thread to attach to."""
        frontend._is_bot_token = True
        frontend._sessions[1] = ("C1", None)
        frontend._app.client.assistant_threads_setStatus = AsyncMock()
        await frontend._set_status(1, "is thinking…")
        frontend._app.client.assistant_threads_setStatus.assert_not_awaited()

    async def test_an_unknown_session_gets_no_status(self, frontend):
        frontend._is_bot_token = True
        frontend._app.client.assistant_threads_setStatus = AsyncMock()
        await frontend._set_status(999, "is thinking…")
        frontend._app.client.assistant_threads_setStatus.assert_not_awaited()


# ---------------------------------------------------------------------------
# Delivery failures
# ---------------------------------------------------------------------------


class TestSendFallsBackToDm:
    """A reply the user never sees is the worst outcome here, so a channel the bot
    was removed from or that got archived falls back to a DM rather than dropping the
    turn's whole answer."""

    def _wire(self, frontend):
        frontend._sessions[1] = ("C1", "1785382860.1")
        frontend._session_sender_ids[1] = "U_ALLOWED"
        frontend._app.client.conversations_open = AsyncMock(
            return_value={"channel": {"id": "D1"}}
        )

    @pytest.mark.parametrize(
        "code", ["not_in_channel", "is_archived", "channel_not_found"]
    )
    async def test_a_fallback_error_reroutes_to_the_dm(self, frontend, code):
        self._wire(frontend)
        posts: list[dict] = []

        async def post(**kwargs):
            posts.append(kwargs)
            if kwargs["channel"] == "C1":
                raise SlackApiError("nope", {"error": code})
            return {"ok": True, "ts": "1785382999.1"}

        frontend._app.client.chat_postMessage = AsyncMock(side_effect=post)
        assert await frontend.send(1, Response(body="the answer")) == []
        assert [p["channel"] for p in posts] == ["C1", "D1"]
        assert "couldn't post my reply" in posts[1]["text"]
        assert "the answer" in posts[1]["text"]
        # Link previews stay off on replies and on the fallback DM: the links
        # are for the user to click, not for Slack to fetch.
        assert posts[0]["unfurl_links"] is False
        assert posts[0]["unfurl_media"] is False
        assert posts[1]["unfurl_links"] is False
        assert posts[1]["unfurl_media"] is False

    async def test_a_non_fallback_error_is_just_logged(self, frontend, caplog):
        """A rate limit or a bad payload is not a routing problem, and DMing on
        every error would double-post whenever the channel post was fine."""
        self._wire(frontend)
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "ratelimited"})
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            assert await frontend.send(1, Response(body="x")) == []
        assert "slack api error ratelimited" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_an_unexpected_exception_is_logged_not_raised(self, frontend, caplog):
        self._wire(frontend)
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=RuntimeError("socket reset")
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            assert await frontend.send(1, Response(body="x")) == []
        assert "failed to post part 1/1" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_not_ok_response_also_falls_back(self, frontend):
        """Slack can answer 200 with ok:false, which is the same problem as raising."""
        self._wire(frontend)
        posts: list[dict] = []

        async def post(**kwargs):
            posts.append(kwargs)
            if kwargs["channel"] == "C1":
                return {"ok": False, "error": "not_in_channel"}
            return {"ok": True, "ts": "1785382999.1"}

        frontend._app.client.chat_postMessage = AsyncMock(side_effect=post)
        await frontend.send(1, Response(body="x"))
        assert [p["channel"] for p in posts] == ["C1", "D1"]

    async def test_a_not_ok_response_that_is_not_reroutable_returns_nothing(
        self, frontend
    ):
        self._wire(frontend)
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ok": False, "error": "invalid_blocks"}
        )
        assert await frontend.send(1, Response(body="x")) == []


class TestFallbackDm:
    async def test_a_session_with_no_known_sender_loses_the_reply(
        self, frontend, caplog
    ):
        """Nothing else identifies who to DM, and the log line is the only record
        the answer existed."""
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert await frontend._fallback_dm(1, Response(body="x"), "C1", "e") == []
        assert "response lost" in "\n".join(r.getMessage() for r in caplog.records)

    async def test_a_dm_that_cannot_be_opened_returns_nothing(self, frontend):
        frontend._session_sender_ids[1] = "U_ALLOWED"
        frontend._app.client.conversations_open = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "user_not_found"})
        )
        assert await frontend._fallback_dm(1, Response(body="x"), "C1", "e") == []

    async def test_a_dm_post_failure_returns_nothing(self, frontend, caplog):
        frontend._session_sender_ids[1] = "U_ALLOWED"
        frontend._app.client.conversations_open = AsyncMock(
            return_value={"channel": {"id": "D1"}}
        )
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=RuntimeError("socket reset")
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            assert await frontend._fallback_dm(1, Response(body="x"), "C1", "e") == []
        assert "DM to U_ALLOWED failed" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_not_ok_dm_returns_nothing(self, frontend, caplog):
        frontend._session_sender_ids[1] = "U_ALLOWED"
        frontend._app.client.conversations_open = AsyncMock(
            return_value={"channel": {"id": "D1"}}
        )
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ok": False, "error": "invalid_blocks"}
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            assert await frontend._fallback_dm(1, Response(body="x"), "C1", "e") == []
        assert "DM post failed" in "\n".join(r.getMessage() for r in caplog.records)

    async def test_a_successful_dm_hands_back_the_attachments(self, frontend, tmp_path):
        """The return value is what the orchestrator archives, so claiming a handoff
        that did not happen would make the outbox re-send next turn."""
        attachment = tmp_path / "report.txt"
        attachment.write_text("body")
        frontend._session_sender_ids[1] = "U_ALLOWED"
        frontend._app.client.conversations_open = AsyncMock(
            return_value={"channel": {"id": "D1"}}
        )
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ok": True, "ts": "1785382999.1"}
        )
        frontend._upload_attachments = AsyncMock()
        handed = await frontend._fallback_dm(
            1, Response(body="x", attachments=[attachment]), "C1", "e"
        )
        assert handed == [attachment]
        frontend._upload_attachments.assert_awaited_once()


class TestOpenDmChannel:
    async def test_the_channel_id_is_cached(self, frontend):
        frontend._app.client.conversations_open = AsyncMock(
            return_value={"channel": {"id": "D1"}}
        )
        assert await frontend._open_dm_channel("U1") == "D1"
        assert await frontend._open_dm_channel("U1") == "D1"
        frontend._app.client.conversations_open.assert_awaited_once()

    async def test_a_failure_is_none_not_an_exception(self, frontend, caplog):
        frontend._app.client.conversations_open = AsyncMock(
            side_effect=RuntimeError("socket reset")
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            assert await frontend._open_dm_channel("U1") is None
        assert "cannot open DM with U1" in "\n".join(
            r.getMessage() for r in caplog.records
        )


class TestUploadFailures:
    async def test_one_bad_file_does_not_drop_the_rest(
        self, frontend, tmp_path, caplog
    ):
        good = tmp_path / "good.txt"
        good.write_text("a")
        bad = tmp_path / "bad.txt"
        bad.write_text("b")
        uploaded: list[str] = []

        async def upload(**kwargs):
            # `file` carries the bytes; `filename` is the name.
            name = kwargs["filename"]
            if name == "bad.txt":
                raise RuntimeError("socket reset")
            uploaded.append(name)
            return {"ok": True, "files": []}

        frontend._app.client.files_upload_v2 = AsyncMock(side_effect=upload)
        frontend._notify_upload_failure = AsyncMock()
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            await frontend._upload_attachments("C1", None, [bad, good])
        assert uploaded == ["good.txt"]
        assert "failed to send bad.txt" in "\n".join(
            r.getMessage() for r in caplog.records
        )
        # One in-thread heads-up, so the user is not left guessing.
        frontend._notify_upload_failure.assert_awaited_once()

    async def test_the_failure_notice_that_cannot_be_posted_is_logged(
        self, frontend, caplog
    ):
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=RuntimeError("socket reset")
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            await frontend._notify_upload_failure("C1", None, ["a.txt"])
        assert "failed to post failure notice" in "\n".join(
            r.getMessage() for r in caplog.records
        )


class TestReplyLimitWarning:
    async def test_a_warning_that_cannot_be_posted_is_logged(self, frontend, caplog):
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=RuntimeError("socket reset")
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            await frontend._warn_reply_limit("C1", None)
        assert "post_notice: failed to post" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_posted_warning_records_its_own_ts(self, frontend):
        """Otherwise the bot re-ingests its own warning as an inbound message."""
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ok": True, "ts": "1785382999.1"}
        )
        await frontend._warn_reply_limit("C1", None)
        assert "1785382999.1" in frontend._our_sent_timestamps

    async def test_a_sender_with_an_id_gets_an_ephemeral_card(self, frontend):
        """The thread is not notified. A thread reply reaches every participant,
        and the budget belongs to one person."""
        frontend._app.client.chat_postEphemeral = AsyncMock(return_value={"ok": True})

        await frontend._warn_reply_limit("C1", "t1", "U_ALLOWED")

        frontend._app.client.chat_postMessage.assert_not_awaited()
        kwargs = frontend._app.client.chat_postEphemeral.call_args.kwargs
        assert kwargs["channel"] == "C1"
        assert kwargs["user"] == "U_ALLOWED"
        assert kwargs["thread_ts"] == "t1"
        assert CONTINUE_COMMAND in kwargs["text"]
        assert kwargs["blocks"][0]["text"]["text"] == kwargs["text"]
        button = kwargs["blocks"][1]["elements"][0]
        assert button["action_id"] == slack_mod.CONTINUE_ACTION_ID
        assert button["value"] == "C1|t1"

    async def test_a_trusted_bot_has_no_recipient_so_the_thread_is_told(self, frontend):
        """A trusted bot carries no user id, so there is no recipient for an
        ephemeral. This is the one path that still notifies the thread."""
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ok": True, "ts": "1785382999.1"}
        )

        await frontend._warn_reply_limit("C1", "t1")

        frontend._app.client.chat_postEphemeral.assert_not_awaited()
        assert frontend._app.client.chat_postMessage.call_args.kwargs["channel"] == "C1"


class TestAnchorPost:
    async def test_a_failed_anchor_is_none(self, frontend, caplog):
        frontend._app.client.chat_postMessage = AsyncMock(
            side_effect=RuntimeError("socket reset")
        )
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            assert await frontend._post_anchor("C1", "Running review") is None
        assert "anchor: failed to post" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_not_ok_anchor_is_none(self, frontend):
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ok": False, "error": "invalid_blocks"}
        )
        assert await frontend._post_anchor("C1", "Running review") is None

    async def test_a_posted_anchor_returns_its_ts_and_records_it(self, frontend):
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ok": True, "ts": "1785382999.1"}
        )
        assert await frontend._post_anchor("C1", "Running review") == "1785382999.1"
        assert "1785382999.1" in frontend._our_sent_timestamps


class TestJobQueueAcknowledgement:
    """The reply must not promise something nothing can deliver: with the trigger on
    by default, an install that never started the worker would otherwise be told
    "I'll reply here when it's done" on a job nothing will ever run, which is a
    failure that looks exactly like success."""

    def _wire(self, frontend):
        frontend._job_queue = MagicMock()
        frontend._job_command = "job"
        frontend._orchestrator = MagicMock()
        frontend._post_notice = AsyncMock()
        frontend._app.client.chat_postMessage = AsyncMock(
            return_value={"ok": True, "ts": "1785382999.1"}
        )
        frontend._app.client.reactions_add = AsyncMock()
        return {
            "type": "message",
            "text": "job go and do the thing",
            "user": "U_ALLOWED",
            "ts": "1785382860.1",
            "channel": "C1",
            # A DM: a channel message would need an @mention before the job
            # trigger is even read, and a missing kind is dropped outright.
            "channel_type": "im",
        }

    async def test_a_live_worker_gets_the_confident_promise(self, frontend):
        event = self._wire(frontend)
        with patch.object(slack_mod, "live_pid", lambda _role: 4242):
            await frontend._ingest_event(event)
        notice = frontend._post_notice.await_args[0][2]
        assert "I'll reply here when it's done" in notice

    async def test_no_worker_says_so_and_names_the_fix(self, frontend):
        event = self._wire(frontend)
        with patch.object(slack_mod, "live_pid", lambda _role: None):
            await frontend._ingest_event(event)
        notice = frontend._post_notice.await_args[0][2]
        assert "no worker is running" in notice
        assert "claude-tui start jobs" in notice, "must name the fix"


class TestThreadContext:
    async def test_an_api_failure_degrades_to_no_context(self, frontend, caplog):
        frontend._app.client.conversations_replies = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "thread_not_found"})
        )
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            assert await frontend._fetch_thread_context("C1", "1.1", "2.2") == ""
        assert "conversations.replies failed" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_an_empty_thread_yields_nothing(self, frontend):
        frontend._app.client.conversations_replies = AsyncMock(
            return_value={"messages": []}
        )
        assert await frontend._fetch_thread_context("C1", "1.1", "2.2") == ""

    async def test_the_current_message_is_not_included(self, frontend):
        """It is about to be sent as the prompt, so repeating it as context would
        have the agent read the same question twice."""
        frontend._app.client.conversations_replies = AsyncMock(
            return_value={
                "messages": [
                    {"ts": "1.1", "text": "earlier question", "user": "U_ALLOWED"},
                    {"ts": "2.2", "text": "the current one", "user": "U_ALLOWED"},
                ]
            }
        )
        frontend._resolve_message_author = AsyncMock(return_value="hoss")
        out = await frontend._fetch_thread_context("C1", "1.1", "2.2")
        assert "earlier question" in out
        assert "the current one" not in out

    async def test_a_message_with_no_usable_text_is_skipped(self, frontend):
        """A bare file share or a reaction-only message contributes nothing, and an
        empty <message> element is noise in the prompt."""
        frontend._app.client.conversations_replies = AsyncMock(
            return_value={
                "messages": [
                    {"ts": "1.1", "text": "", "user": "U_ALLOWED"},
                    {"ts": "1.2", "text": "real content", "user": "U_ALLOWED"},
                ]
            }
        )
        frontend._resolve_message_author = AsyncMock(return_value="hoss")
        out = await frontend._fetch_thread_context("C1", "1.1", "9.9")
        assert out.count("<message") == 1
        assert "real content" in out

    async def test_a_thread_of_only_empty_messages_yields_nothing(self, frontend):
        frontend._app.client.conversations_replies = AsyncMock(
            return_value={"messages": [{"ts": "1.1", "text": "", "user": "U_ALLOWED"}]}
        )
        frontend._resolve_message_author = AsyncMock(return_value="hoss")
        assert await frontend._fetch_thread_context("C1", "1.1", "9.9") == ""

    async def test_block_content_is_folded_in_alongside_the_text(self, frontend):
        """An app-bot post carries its body in section blocks, with `text` holding
        only a degraded fallback. rich_text blocks are deliberately not folded in:
        for an ordinary user message they just duplicate `text`.
        """
        frontend._app.client.conversations_replies = AsyncMock(
            return_value={
                "messages": [
                    {
                        "ts": "1.1",
                        "text": "see this",
                        "user": "U_ALLOWED",
                        "blocks": [
                            {
                                "type": "section",
                                "text": {"type": "mrkdwn", "text": "quoted body"},
                            }
                        ],
                    }
                ]
            }
        )
        frontend._resolve_message_author = AsyncMock(return_value="hoss")
        out = await frontend._fetch_thread_context("C1", "1.1", "9.9")
        assert "see this" in out
        assert "quoted body" in out


class TestSenderIdentityFallsBackToTheChat:
    """Identity routes prompts and memory. An unseen session must still get a
    stable value rather than None leaking into a path or a prompt."""

    def test_a_known_session_reports_its_slack_user_id(self):
        frontend = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        frontend._session_sender_ids[42] = "U_ALICE"
        assert frontend.sender_identity(42) == "U_ALICE"

    def test_an_unknown_session_reports_the_chat_id(self):
        frontend = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        assert frontend.sender_identity(42) == "42"


# ---------------------------------------------------------------------------
# Pending-turn routing: what a replay after a restart needs
# ---------------------------------------------------------------------------


class TestRouteForAndRestore:
    def test_the_thread_pair_is_what_gets_journaled(self, frontend):
        """`_session_key` is a one-way hash of (channel, thread_ts), so the chat id
        alone cannot address the thread again after a restart."""
        chat_id = _session_key("C1", "111.222")
        frontend._remember_session(chat_id, "C1", "111.222")

        assert frontend.route_for(chat_id) == {
            "channel": "C1",
            "thread_ts": "111.222",
        }

    def test_the_message_that_asked_is_journaled_too(self, frontend):
        """The thread is where the reply goes; this is where the reactions go.
        Without it a resumed turn runs with no hourglass and no eyes, and the
        person cannot tell it came back."""
        chat_id = _session_key("C1", "111.222")
        frontend._remember_session(chat_id, "C1", "111.222")
        frontend._pending_msg.setdefault(chat_id, deque()).append(("C1", "333.444"))

        assert frontend.route_for(chat_id)["message_ts"] == "333.444"

    def test_the_newest_pending_message_is_the_one_journaled(self, frontend):
        """`route_for` runs during enqueue, after the frontend appended this
        turn's message, so the last entry is this turn's."""
        chat_id = _session_key("C1", None)
        frontend._remember_session(chat_id, "C1", None)
        pending = frontend._pending_msg.setdefault(chat_id, deque())
        pending.append(("C1", "1.0"))
        pending.append(("C1", "2.0"))

        assert frontend.route_for(chat_id)["message_ts"] == "2.0"

    def test_restoring_makes_the_reaction_lifecycle_work_again(self, frontend):
        """`notify_start` pops from `_pending_msg` to swap hourglass for eyes. This
        is what makes a silent resume visible in the one place it should be."""
        chat_id = _session_key("C1", "111.222")

        frontend.restore_route(
            chat_id,
            {"channel": "C1", "thread_ts": "111.222", "message_ts": "333.444"},
        )

        assert list(frontend._pending_msg[chat_id]) == [("C1", "333.444")]

    def test_replayed_messages_queue_in_the_order_they_are_restored(self, frontend):
        """notify_start pops from the left, so oldest first has to stay oldest."""
        chat_id = 4242
        for ts in ("1.0", "2.0"):
            frontend.restore_route(chat_id, {"channel": "C1", "message_ts": ts})

        assert [ts for _channel, ts in frontend._pending_msg[chat_id]] == ["1.0", "2.0"]

    def test_a_route_without_a_message_restores_the_thread_alone(self, frontend):
        """A turn journaled before this field existed, or one with no message
        behind it (a slash command). The reply still has to reach the thread."""
        chat_id = 4242

        frontend.restore_route(chat_id, {"channel": "C1", "thread_ts": "1.0"})

        assert frontend._sessions[chat_id] == ("C1", "1.0")
        assert chat_id not in frontend._pending_msg

    def test_a_channel_level_session_journals_a_null_thread(self, frontend):
        chat_id = _session_key("C1", None)
        frontend._remember_session(chat_id, "C1", None)

        assert frontend.route_for(chat_id) == {"channel": "C1", "thread_ts": None}

    def test_an_unknown_session_journals_nothing(self, frontend):
        assert frontend.route_for(_session_key("C-nope", None)) == {}

    def test_a_session_with_no_pending_message_journals_only_the_thread(self, frontend):
        chat_id = _session_key("C1", None)
        frontend._remember_session(chat_id, "C1", None)

        assert "message_ts" not in frontend.route_for(chat_id)

    def test_restoring_makes_the_thread_reachable_again(self, frontend):
        """The same move the suggestion-tap path makes: `_sessions` is empty after
        a restart, so a replayed turn would run and have nowhere to post."""
        chat_id = _session_key("C1", "111.222")

        frontend.restore_route(chat_id, {"channel": "C1", "thread_ts": "111.222"})

        assert frontend._sessions[chat_id] == ("C1", "111.222")

    def test_a_journaled_route_round_trips(self, frontend):
        chat_id = _session_key("C7", "9.9")
        frontend._remember_session(chat_id, "C7", "9.9")
        route = frontend.route_for(chat_id)
        frontend._sessions.clear()  # what a restart leaves behind

        frontend.restore_route(chat_id, route)

        assert frontend._sessions[chat_id] == ("C7", "9.9")

    @pytest.mark.parametrize("route", [{}, {"channel": ""}, {"channel": 42}])
    def test_a_route_without_a_channel_is_refused_not_half_registered(
        self, frontend, route, caplog
    ):
        """A half-session is worse than none: `send` would fail on it later,
        somewhere far from here."""
        chat_id = 12345
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            frontend.restore_route(chat_id, route)

        assert chat_id not in frontend._sessions
        assert "cannot restore" in caplog.text

    def test_a_junk_thread_ts_degrades_to_the_channel_root(self, frontend):
        chat_id = 999
        frontend.restore_route(chat_id, {"channel": "C1", "thread_ts": 12.5})

        assert frontend._sessions[chat_id] == ("C1", None)


class TestSessionFacts:
    async def test_a_dm_thread_reports_its_ids(self, frontend):
        chat_id = _session_key("D1", "111.222")
        frontend._remember_session(chat_id, "D1", "111.222")
        frontend._sender_names[chat_id] = "hoss"
        frontend._session_sender_ids[chat_id] = "U_HOSS"
        await frontend._resolve_session_metadata(
            chat_id, "hoss", "U_HOSS", "D1", "im", "111.222"
        )
        assert frontend.session_facts(chat_id) == {
            "conversation": "dm D1",
            "thread": "111.222",
            "sender_id": "U_HOSS",
            "sender_name": "hoss",
        }

    async def test_a_channel_root_reports_its_name(self, frontend):
        chat_id = _session_key("C1", None)
        frontend._remember_session(chat_id, "C1", None)
        frontend._app.client.conversations_info.return_value = {
            "channel": {"name": "general", "is_private": False}
        }
        await frontend._resolve_session_metadata(
            chat_id, "hoss", "U_HOSS", "C1", "channel", ""
        )
        facts = frontend.session_facts(chat_id)
        assert facts["conversation"] == "channel C1 #general"
        assert facts["thread"] == "root"

    def test_an_unknown_session_reports_nothing(self, frontend):
        assert frontend.session_facts(4242) == {}


class TestRouteCarriesTheWorkspace:
    """A replay runs before any message resolves the thread, and `restore_route`
    has no Slack client to ask. Without the resolved names in the journal a
    replayed turn ran in `slack/<session key>`, a directory nothing else uses:
    nine of them on one deployment, each holding one orphaned transcript."""

    async def _resolved_dm(self, frontend) -> int:
        chat_id = _session_key("D1", "111.222")
        frontend._remember_session(chat_id, "D1", "111.222")
        frontend._sender_names[chat_id] = "hoss"
        frontend._session_sender_ids[chat_id] = "U_HOSS"
        await frontend._resolve_session_metadata(
            chat_id, "hoss", "U_HOSS", "D1", "im", "111.222"
        )
        return chat_id

    async def test_a_resolved_session_journals_its_workspace(self, frontend):
        chat_id = await self._resolved_dm(frontend)

        assert frontend.route_for(chat_id)["workspace"] == {
            "name": "dm/U_HOSS",
            "legacy": "dm-hoss-111-222",
            "thread_key": "111-222",
            "sender_id": "U_HOSS",
            "sender_name": "hoss",
            "context": "dm (private)",
            "channel_name": "",
        }

    def test_an_unresolved_session_journals_no_workspace(self, frontend):
        chat_id = _session_key("C1", "1.0")
        frontend._remember_session(chat_id, "C1", "1.0")

        assert "workspace" not in frontend.route_for(chat_id)

    async def test_a_replayed_turn_runs_in_the_conversation_workspace(self, frontend):
        chat_id = await self._resolved_dm(frontend)
        route = frontend.route_for(chat_id)
        frontend._forget_session(chat_id)  # what a restart leaves behind

        frontend.restore_route(chat_id, route)

        assert frontend.workspace_name(chat_id) == "slack/dm/U_HOSS"
        assert frontend.legacy_workspace(chat_id) == LegacyWorkspace(
            "slack/dm-hoss-111-222", "111-222"
        )
        assert frontend.sender_identity(chat_id) == "U_HOSS"
        assert frontend.sender_name(chat_id) == "hoss"
        assert frontend.channel_context(chat_id) == "dm (private)"

    async def test_a_channel_route_round_trips_its_name(self, frontend):
        chat_id = _session_key("C1", None)
        frontend._remember_session(chat_id, "C1", None)
        frontend._app.client.conversations_info.return_value = {
            "channel": {"name": "general", "is_private": False}
        }
        await frontend._resolve_session_metadata(
            chat_id, "hoss", "U_HOSS", "C1", "channel", ""
        )
        route = frontend.route_for(chat_id)
        frontend._forget_session(chat_id)

        frontend.restore_route(chat_id, route)

        assert frontend.workspace_name(chat_id) == "slack/channel/C1"
        assert frontend._channel_names[chat_id] == "general"
        assert frontend._thread_keys[chat_id] == "root"

    def test_a_route_from_before_the_field_keeps_the_old_fallback(self, frontend):
        chat_id = _session_key("C1", "1.0")

        frontend.restore_route(chat_id, {"channel": "C1", "thread_ts": "1.0"})

        assert frontend.workspace_name(chat_id) == f"slack/{chat_id}"

    @pytest.mark.parametrize(
        "workspace", ["dm/U1", {"name": 7}, {"name": ""}, {"legacy": "x"}]
    )
    def test_a_junk_workspace_is_ignored(self, frontend, workspace):
        chat_id = _session_key("C1", "1.0")

        frontend.restore_route(
            chat_id, {"channel": "C1", "thread_ts": "1.0", "workspace": workspace}
        )

        assert chat_id not in frontend._workspace_names

    def test_optional_fields_missing_leave_their_defaults(self, frontend):
        chat_id = _session_key("C1", "1.0")

        frontend.restore_route(
            chat_id,
            {"channel": "C1", "thread_ts": "1.0", "workspace": {"name": "dm/U1"}},
        )

        assert frontend.workspace_name(chat_id) == "slack/dm/U1"
        assert frontend.legacy_workspace(chat_id) is None
        assert frontend.sender_identity(chat_id) == str(chat_id)
        assert frontend._thread_keys[chat_id] == "root"

    async def test_a_known_session_is_not_overwritten(self, frontend):
        chat_id = await self._resolved_dm(frontend)

        frontend.restore_route(
            chat_id,
            {
                "channel": "D1",
                "thread_ts": "111.222",
                "workspace": {"name": "dm/U_OTHER"},
            },
        )

        assert frontend.workspace_name(chat_id) == "slack/dm/U_HOSS"


class TestResumedReactions:
    async def test_a_leftover_eyes_reaction_is_not_a_warning(self, frontend, caplog):
        """A force-killed daemon leaves its :eyes: on the message, so the resume
        legitimately tries to add them again. Warning about that would make the
        recovery path noisy about working correctly."""
        frontend._app.client.reactions_add = AsyncMock(
            side_effect=Exception("already_reacted")
        )

        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._react("C1", "1.0", "eyes")

        assert caplog.text == ""

    async def test_a_real_reaction_failure_is_still_a_warning(self, frontend, caplog):
        frontend._app.client.reactions_add = AsyncMock(
            side_effect=Exception("channel_not_found")
        )

        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._react("C1", "1.0", "eyes")

        assert "failed to add" in caplog.text


class TestInterruptedIsAReactionNotAMessage:
    """A stop costs nobody an answer now, so prose about it is the daemon
    narrating its own lifecycle -- once per stop, and `r` is two stops."""

    async def test_the_running_message_is_marked_as_interrupted(self, frontend):
        chat_id = 4242
        frontend._in_flight[chat_id] = ("C1", "1.0")
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()
        frontend.send = AsyncMock()

        await frontend.notify_interrupted(chat_id, running=True, queued=0)

        frontend.send.assert_not_awaited()
        assert (
            frontend._app.client.reactions_remove.await_args.kwargs["name"]
            == slack_mod.RUNNING_EMOJI
        )
        assert (
            frontend._app.client.reactions_add.await_args.kwargs["name"]
            == slack_mod.INTERRUPTED_EMOJI
        )

    async def test_interrupted_does_not_reuse_the_queue_mark(self, frontend):
        """Two states sharing a glyph is how a restart becomes indistinguishable
        from a message waiting its turn."""
        assert slack_mod.INTERRUPTED_EMOJI != slack_mod.QUEUED_EMOJI

    async def test_queued_messages_are_marked_too(self, frontend):
        chat_id = 4242
        frontend._in_flight[chat_id] = ("C1", "1.0")
        frontend._pending_msg[chat_id] = deque([("C1", "2.0"), ("C1", "3.0")])
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()

        await frontend.notify_interrupted(chat_id, running=True, queued=2)

        marked = [
            call.kwargs["timestamp"]
            for call in frontend._app.client.reactions_add.await_args_list
        ]
        assert marked == ["1.0", "2.0", "3.0"]

    async def test_a_turn_with_no_message_behind_it_falls_back_to_words(self, frontend):
        """A slash command or a picker run has nothing to react to."""
        frontend.send = AsyncMock()

        await frontend.notify_interrupted(4242, running=True, queued=0)

        body = frontend.send.await_args.args[1].body
        assert "Restarting" in body

    async def test_the_interrupted_mark_becomes_eyes_when_the_turn_resumes(
        self, frontend
    ):
        """The pair of them is the whole signal: interrupted goes back to waiting,
        and the resume moves it to running with no message either way."""
        chat_id = 4242
        frontend._in_flight[chat_id] = ("C1", "1.0")
        frontend._app.client.reactions_add = AsyncMock()
        frontend._app.client.reactions_remove = AsyncMock()
        frontend._set_status = AsyncMock()

        await frontend.notify_interrupted(chat_id, running=True, queued=0)
        # What the journal replays through: the route comes back, then the turn.
        frontend.restore_route(chat_id, {"channel": "C1", "message_ts": "1.0"})
        await frontend.notify_start(chat_id)

        removed = [
            call.kwargs["name"]
            for call in frontend._app.client.reactions_remove.await_args_list
        ]
        added = [
            call.kwargs["name"]
            for call in frontend._app.client.reactions_add.await_args_list
        ]
        # The resume clears both waiting marks: a turn can have been queued behind
        # other work, interrupted by a restart, or both.
        assert removed == [
            slack_mod.RUNNING_EMOJI,
            slack_mod.QUEUED_EMOJI,
            slack_mod.INTERRUPTED_EMOJI,
        ]
        assert added == [slack_mod.INTERRUPTED_EMOJI, slack_mod.RUNNING_EMOJI]


class TestRefusalsAreTraceable:
    """A refused message has to leave a record a deployed daemon actually keeps.

    Every branch that drops a message used to log at DEBUG, and this install
    runs at INFO, so a message refused in production left nothing to read.
    """

    def test_a_refusal_that_can_eat_a_human_message_is_logged_at_info(self, caplog):
        with caplog.at_level(logging.INFO, logger="claude_on_the_fly.slack"):
            SlackFrontend._skip(True, "sender %s in blocked_senders", "U123")

        assert "skipped: sender U123 in blocked_senders" in caplog.text
        assert [r.levelname for r in caplog.records] == ["INFO"]

    def test_routine_refusals_stay_at_debug(self, caplog):
        """An untrusted bot posted 88 times in one day on this install. At INFO
        that volume would bury the refusals worth reading."""
        with caplog.at_level(logging.INFO, logger="claude_on_the_fly.slack"):
            SlackFrontend._skip(False, "untrusted bot_message bot_id=%s", "B9")

        assert caplog.records == []

        with caplog.at_level(logging.DEBUG, logger="claude_on_the_fly.slack"):
            SlackFrontend._skip(False, "untrusted bot_message bot_id=%s", "B9")

        assert "skipped: untrusted bot_message bot_id=B9" in caplog.text

    def test_the_arguments_are_left_for_the_logger_to_interpolate(self, caplog):
        """Not pre-formatted: a message body reaching a skip reason could carry
        a stray `%s`, and eager formatting would raise inside the log call."""
        with caplog.at_level(logging.INFO, logger="claude_on_the_fly.slack"):
            SlackFrontend._skip(True, "already processed ts=%s", "100%s.5")

        assert "ts=100%s.5" in caplog.text


# ---------------------------------------------------------------------------
# Handler failures
# ---------------------------------------------------------------------------


class TestHandlerFailures:
    async def test_a_failure_before_the_orchestrator_is_set_still_raises(
        self, frontend
    ):
        event = {"ts": "1.0", "channel": "D1", "user": "U_ALLOWED", "text": "hi"}
        with (
            patch.object(frontend, "_process_event", side_effect=NameError("x")),
            pytest.raises(NameError),
        ):
            await frontend._ingest_event(event)

    async def test_bolt_still_logs_and_the_orchestrator_hears(
        self, monkeypatch, caplog
    ):
        """A real AsyncApp: the re-raise must reach Bolt's own log line."""
        from slack_bolt.request.async_request import AsyncBoltRequest
        from slack_sdk.web.async_slack_response import AsyncSlackResponse

        # Bolt authorizes each request with auth.test on a client it builds per
        # request, so the answer has to be patched on the class to stay offline.
        auth = AsyncSlackResponse(
            client=None,
            http_verb="POST",
            api_url="https://slack.com/api/auth.test",
            req_args={},
            data={"ok": True, "user_id": "U_SELF", "team_id": "T1"},
            headers={},
            status_code=200,
        )
        monkeypatch.setattr(
            "slack_sdk.web.async_client.AsyncWebClient.auth_test",
            AsyncMock(return_value=auth),
        )
        frontend = SlackFrontend("xapp-tok", "xoxp-tok", "U_SELF")
        frontend._orchestrator = MagicMock()
        frontend._orchestrator.note_handler_failure = AsyncMock()
        broken = NameError("name 'event_origin' is not defined")
        monkeypatch.setattr(frontend, "_process_event", AsyncMock(side_effect=broken))

        @frontend._app.event({"type": "message"})
        async def handle_message(event):
            await frontend._ingest_event(event)

        body = {
            "type": "event_callback",
            "team_id": "T1",
            "event": {"type": "message", "channel": "D1", "user": "U1", "ts": "1.0"},
        }
        await frontend._app.async_dispatch(
            AsyncBoltRequest(body=body, mode="socket_mode")
        )
        for _ in range(50):
            if "Failed to run listener function" in caplog.text:
                break
            await asyncio.sleep(0.01)

        frontend._orchestrator.note_handler_failure.assert_awaited_once_with(broken)
        assert (
            "Failed to run listener function "
            "(error: name 'event_origin' is not defined)" in caplog.text
        )


# ---------------------------------------------------------------------------
# Catch-up gaps: thread replies, paging, mark-at-hand-off, failed-event retry
# ---------------------------------------------------------------------------


def _watermark_file() -> Path:
    return slack_mod.DATA_DIR / "state" / "slack.watermarks.json"


def _failed_file() -> Path:
    return slack_mod.DATA_DIR / "state" / "slack.failed_events.json"


def _dm(ts: str, text: str = "hello", **extra) -> dict:
    return {
        "ts": ts,
        "channel": "D1",
        "channel_type": "im",
        "user": "U_ALLOWED",
        "text": text,
        **extra,
    }


class TestCatchupThreads:
    @pytest.fixture(autouse=True)
    def _no_age_limit(self, monkeypatch):
        """These use small literal timestamps. The window has its own test."""
        monkeypatch.setattr(slack_mod, "DEFAULT_MAX_AGE_SECONDS", float("inf"))

    async def test_a_thread_reply_records_a_thread_watermark(self, frontend):
        root = str(time.time() - 10)
        reply = str(time.time())
        await frontend._ingest_event(_dm(reply, thread_ts=root))

        # Only the thread moves. A live reply arriving while catch-up runs must
        # not push the channel past a top-level message missed in the outage.
        rows = SlackWatermarks(_watermark_file()).recent()
        assert {(row.channel, row.thread_ts, row.ts) for row in rows} == {
            ("D1", root, reply),
        }
        assert frontend._active_threads[("D1", root)] == reply
        assert "D1" not in frontend._active_channels

    async def test_a_root_message_records_its_thread_watermark(self, frontend):
        """COTF answers a root in a thread, so the sender's next reply lands
        there. Without the root's entry, a reply sent while the daemon is down
        is never fetched."""
        root = str(time.time())
        await frontend._ingest_event(_dm(root))

        assert frontend._active_threads == {("D1", root): root}
        assert [row.thread_ts for row in frontend._watermarks.recent()] == ["", root]

    async def test_a_thread_reply_missed_during_downtime_is_ingested(self, frontend):
        root = str(time.time() - 60)
        seen = str(time.time() - 30)
        missed = str(time.time() - 5)
        SlackWatermarks(_watermark_file()).record("D1", seen, "im", thread_ts=root)
        frontend._app.client.conversations_history.return_value = {"messages": []}
        frontend._app.client.conversations_replies = AsyncMock(
            return_value={
                "messages": [
                    {
                        "ts": root,
                        "thread_ts": root,
                        "user": "U_ALLOWED",
                        "text": "root",
                    },
                    {
                        "ts": missed,
                        "thread_ts": root,
                        "user": "U_ALLOWED",
                        "text": "reply sent while down",
                    },
                ]
            }
        )

        await frontend._on_hello(event={}, say=None)

        # The first call is the catch-up read. A later one is the new session
        # fetching its thread context, which is not what this test is about.
        assert frontend._app.client.conversations_replies.await_args_list[
            0
        ].kwargs == dict(
            channel="D1",
            ts=root,
            oldest=seen,
            inclusive=False,
            limit=slack_mod.CATCHUP_PAGE_SIZE,
        )
        frontend._on_message.assert_awaited_once()
        assert "reply sent while down" in frontend._on_message.await_args.args[1]
        assert root not in frontend._processed_ts

    async def test_restore_merges_thread_entries_without_moving_back(self, frontend):
        latest = str(time.time())
        SlackWatermarks(_watermark_file()).record(
            "D1", str(float(latest) - 10), "im", thread_ts="50.0"
        )
        frontend._active_threads[("D1", "50.0")] = latest

        assert frontend._restore_watermarks() == 1
        assert frontend._active_threads[("D1", "50.0")] == latest
        assert frontend._channel_types["D1"] == "im"

    async def test_a_five_hour_old_watermark_is_restored(self, frontend):
        SlackWatermarks(_watermark_file()).record(
            "D1", str(time.time() - 5 * 3600), "im"
        )

        assert frontend._restore_watermarks() == 1
        assert "D1" in frontend._active_channels

    async def test_a_replies_failure_continues_with_the_next_entry(self, frontend):
        frontend._active_threads = {("C1", "50.0"): "100.0"}
        frontend._active_channels = {"C2": "200.0"}
        frontend._app.client.conversations_replies = AsyncMock(
            side_effect=Exception("network")
        )
        frontend._app.client.conversations_history.return_value = {
            "messages": [{"ts": "201.0", "text": "ok"}]
        }
        with patch.object(frontend, "_ingest_event", new_callable=AsyncMock) as ingest:
            await frontend._catchup()

        frontend._app.client.conversations_replies.assert_awaited_once()
        assert [call.args[0]["ts"] for call in ingest.await_args_list] == ["201.0"]


class TestCatchupPaging:
    @pytest.fixture(autouse=True)
    def _no_age_limit(self, monkeypatch):
        """These use small literal timestamps. The window has its own test."""
        monkeypatch.setattr(slack_mod, "DEFAULT_MAX_AGE_SECONDS", float("inf"))

    async def test_25_new_messages_are_ingested_across_pages_oldest_first(
        self, frontend
    ):
        frontend._active_channels = {"C1": "100.0"}
        # Slack's history pages run newest first.
        newest = [{"ts": f"{125 - i}.0", "text": f"m{125 - i}"} for i in range(25)]
        frontend._app.client.conversations_history.side_effect = [
            {
                "messages": newest[:20],
                "has_more": True,
                "response_metadata": {"next_cursor": "page2"},
            },
            {"messages": newest[20:], "response_metadata": {"next_cursor": ""}},
        ]
        with patch.object(frontend, "_ingest_event", new_callable=AsyncMock) as ingest:
            await frontend._catchup()

        assert [call.args[0]["ts"] for call in ingest.await_args_list] == [
            f"{101 + i}.0" for i in range(25)
        ]
        calls = frontend._app.client.conversations_history.await_args_list
        assert calls[0].kwargs == {
            "channel": "C1",
            "oldest": "100.0",
            "inclusive": False,
            "limit": slack_mod.CATCHUP_PAGE_SIZE,
        }
        assert calls[1].kwargs["cursor"] == "page2"

    async def test_the_total_cap_stops_and_warns(self, frontend, monkeypatch, caplog):
        monkeypatch.setattr(slack_mod, "MAX_CATCHUP_MESSAGES", 3)
        frontend._active_channels = {"C1": "100.0", "C2": "200.0"}
        frontend._app.client.conversations_history.side_effect = [
            {"messages": [{"ts": f"{100 + i}.5"} for i in range(5)]},
            {"messages": [{"ts": "201.0"}]},
        ]
        with (
            patch.object(frontend, "_ingest_event", new_callable=AsyncMock) as ingest,
            caplog.at_level(logging.WARNING),
        ):
            await frontend._catchup()

        assert [call.args[0]["ts"] for call in ingest.await_args_list] == [
            "100.5",
            "101.5",
            "102.5",
        ]
        # The cap stops the scan, so the second conversation is not even read.
        assert frontend._app.client.conversations_history.await_count == 1
        assert "cap of 3" in caplog.text
        assert "2 message(s) left" in caplog.text
        assert "1 conversation(s) not scanned" in caplog.text

    async def test_a_message_that_raises_does_not_stop_the_scan(self, frontend):
        frontend._active_channels = {"C1": "100.0"}
        frontend._app.client.conversations_history.return_value = {
            "messages": [{"ts": "102.0"}, {"ts": "101.0"}]
        }
        with patch.object(
            frontend,
            "_ingest_event",
            new_callable=AsyncMock,
            side_effect=[RuntimeError("bug"), None],
        ) as ingest:
            await frontend._catchup()

        assert ingest.await_count == 2


class TestMarkProcessedAtHandOff:
    async def test_a_failure_building_the_turn_leaves_it_unprocessed(self, frontend):
        event = _dm(str(time.time()))
        with (
            patch.object(slack_mod, "sender_marker", side_effect=RuntimeError("bug")),
            pytest.raises(RuntimeError),
        ):
            await frontend._ingest_event(dict(event))

        assert event["ts"] not in frontend._processed_ts
        assert len(frontend._watermarks) == 0


class TestFailedEventRetry:
    async def test_a_failure_before_hand_off_is_stored_and_replayed_once(
        self, frontend
    ):
        event = _dm(str(time.time()), "lost to a bug")
        with (
            patch.object(frontend, "_identify_session", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            await frontend._ingest_event(dict(event))
        assert _failed_file().exists()
        assert len(frontend._failed_events) == 1

        await frontend._catchup()
        await frontend._catchup()

        frontend._on_message.assert_awaited_once()
        assert "lost to a bug" in frontend._on_message.await_args.args[1]
        assert len(frontend._failed_events) == 0

    async def test_a_failure_after_hand_off_is_not_stored(self, frontend, caplog):
        event = _dm(str(time.time()))
        frontend._on_message.side_effect = RuntimeError("agent side")
        with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
            await frontend._ingest_event(dict(event))

        assert len(frontend._failed_events) == 0
        assert "already marked processed" in caplog.text

    async def test_reconnects_during_an_outage_keep_it_for_the_fix(self, frontend):
        """Each reconnect replays and fails again while the bug is live. The
        restart that ships the fix must still find the event."""
        event = _dm(str(time.time()), "sent during the outage")
        with patch.object(frontend, "_identify_session", side_effect=RuntimeError):
            with pytest.raises(RuntimeError):
                await frontend._ingest_event(dict(event))
            for _ in range(4):
                await frontend._catchup()
        assert len(frontend._failed_events) == 1

        await frontend._catchup()

        frontend._on_message.assert_awaited_once()
        assert len(frontend._failed_events) == 0

    async def test_initial_connection_without_watermarks_replays_failures(
        self, frontend
    ):
        event = _dm(str(time.time()), "stored before restart")
        with (
            patch.object(frontend, "_identify_session", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            await frontend._ingest_event(dict(event))
        # A new process: nothing in memory, only the files.
        frontend._failed_events_cache = None
        frontend._processed_events_cache = None
        frontend._connected_once = False
        assert len(frontend._watermarks) == 0

        await frontend._on_hello(event={}, say=None)

        frontend._on_message.assert_awaited_once()
        assert "stored before restart" in frontend._on_message.await_args.args[1]
        assert len(frontend._failed_events) == 0

    async def test_a_replay_that_fails_after_hand_off_is_cleared(self, frontend):
        event = _dm(str(time.time()))
        frontend._failed_events.record_failure(dict(event))
        frontend._on_message.side_effect = RuntimeError("agent side")

        await frontend._catchup()

        assert len(frontend._failed_events) == 0

    def test_the_store_is_reread_when_the_data_dir_moves(
        self, frontend, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path / "one")
        frontend._failed_events.record_failure(_dm(str(time.time())))
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path / "two")

        assert len(frontend._failed_events) == 0


class TestCatchupReviewFixes:
    async def test_skipped_messages_advance_the_position_past_the_cap(
        self, frontend, monkeypatch
    ):
        """A busy channel whose messages are all skipped used to spend the cap
        on the same messages every scan and never reach later conversations."""
        monkeypatch.setattr(slack_mod, "MAX_CATCHUP_MESSAGES", 2)
        base = time.time() - 60
        start = str(base)
        stamps = [str(base + i) for i in (1, 2, 3)]
        frontend._active_channels = {"D1": start}
        frontend._channel_types["D1"] = "im"
        frontend._app.client.conversations_history.return_value = {
            "messages": [
                {"ts": ts, "user": "U_STRANGER", "text": "not for us"}
                for ts in reversed(stamps)
            ]
        }

        await frontend._catchup()

        frontend._on_message.assert_not_awaited()
        assert frontend._active_channels["D1"] == stamps[1]
        assert [row.ts for row in SlackWatermarks(_watermark_file()).recent()] == [
            stamps[1]
        ]
        await frontend._catchup()
        second = frontend._app.client.conversations_history.await_args_list[1]
        assert second.kwargs["oldest"] == stamps[1]

    async def test_a_raising_message_still_advances_the_position(self, frontend):
        frontend._active_threads = {("C1", "50.0"): str(time.time() - 60)}
        missed = str(time.time() - 5)
        frontend._app.client.conversations_replies = AsyncMock(
            return_value={"messages": [{"ts": missed}]}
        )
        with patch.object(
            frontend, "_ingest_event", new_callable=AsyncMock, side_effect=RuntimeError
        ):
            await frontend._catchup()

        assert frontend._active_threads[("C1", "50.0")] == missed

    async def test_hello_stores_the_app_id(self, frontend):
        frontend._on_hello = AsyncMock()
        await frontend._on_socket_message(
            None, {"type": "hello", "connection_info": {"app_id": "A_COTF"}}, ""
        )
        await frontend._hello_task

        assert frontend._app_id == "A_COTF"

    async def test_catchup_skips_posts_by_our_own_app(self, frontend):
        """Our replies leave the dedupe ledger once it rolls over, and a job
        result posted with the worker's bot token never enters it."""
        frontend._app_id = "A_COTF"
        base = time.time() - 60
        frontend._active_channels = {"D1": str(base)}
        frontend._channel_types["D1"] = "im"
        own = {"user": "U_ALLOWED", "text": "our reply", "app_id": "A_COTF"}
        own_profile = {
            "user": "U_ALLOWED",
            "text": "job result",
            "bot_profile": {"app_id": "A_COTF"},
        }
        real = {"user": "U_ALLOWED", "text": "a real question"}
        frontend._app.client.conversations_history.return_value = {
            "messages": [
                {**real, "ts": str(base + 3)},
                {**own_profile, "ts": str(base + 2)},
                {**own, "ts": str(base + 1)},
            ]
        }

        await frontend._catchup()

        frontend._on_message.assert_awaited_once()
        assert "a real question" in frontend._on_message.await_args.args[1]
        assert frontend._active_channels["D1"] == str(base + 3)

    async def test_bot_token_catchup_skips_its_own_user(self, bot_frontend):
        base = time.time() - 60
        bot_frontend._active_channels = {"D1": str(base)}
        bot_frontend._channel_types["D1"] = "im"
        bot_frontend._is_bot_conversation = AsyncMock(return_value=True)
        bot_frontend._app.client.conversations_history = AsyncMock(
            return_value={
                "messages": [{"ts": str(base + 1), "user": "U_SELF", "text": "ours"}]
            }
        )

        await bot_frontend._catchup()

        bot_frontend._on_message.assert_not_awaited()

    async def test_a_live_event_from_our_app_is_left_alone(self, frontend):
        """Bolt filters self events on the live path; this rule is catch-up only."""
        frontend._app_id = "A_COTF"
        await frontend._ingest_event(
            _dm(str(time.time()), "from a shortcut", app_id="A_COTF")
        )
        frontend._on_message.assert_awaited_once()

    async def test_stop_is_marked_processed_and_moves_the_position(self, frontend):
        """Unmarked, every reconnect re-read it and aborted the next turn."""
        frontend._orchestrator = MagicMock()
        frontend._orchestrator.abort = AsyncMock(return_value=True)
        event = _dm(str(time.time()), "$stop")

        await frontend._ingest_event(dict(event))
        await frontend._ingest_event(dict(event))

        frontend._orchestrator.abort.assert_awaited_once()
        assert f"D1:{event['ts']}" in frontend._processed_ts
        assert frontend._active_channels["D1"] == event["ts"]

    async def test_a_gated_message_moves_the_position_but_stays_unprocessed(
        self, frontend
    ):
        event = _dm(str(time.time()), "over budget")
        frontend._reply_counts[_session_key("D1", event["ts"])] = 10**6
        with patch.object(frontend, "_schedule_reply_limit_warning"):
            await frontend._ingest_event(dict(event))

        frontend._on_message.assert_not_awaited()
        assert frontend._active_channels["D1"] == event["ts"]
        assert event["ts"] not in frontend._processed_ts

    async def test_replies_stop_paging_once_past_the_budget(
        self, frontend, monkeypatch
    ):
        monkeypatch.setattr(slack_mod, "MAX_CATCHUP_MESSAGES", 3)
        base = time.time() - 60
        frontend._active_threads = {("C1", "50.0"): str(base)}
        pages = [
            {
                "messages": [
                    {"ts": str(base + 2 * i + 1)},
                    {"ts": str(base + 2 * i + 2)},
                ],
                "response_metadata": {"next_cursor": f"page{i + 2}"},
            }
            for i in range(3)
        ]
        frontend._app.client.conversations_replies = AsyncMock(side_effect=pages)
        with patch.object(frontend, "_ingest_event", new_callable=AsyncMock) as ingest:
            await frontend._catchup()

        assert frontend._app.client.conversations_replies.await_count == 2
        assert ingest.await_count == 3

    async def test_history_stops_paging_once_past_the_budget(
        self, frontend, monkeypatch
    ):
        # Checked live: with only `oldest` set, the first history page holds the
        # oldest messages, each page newest first. Stopping keeps the oldest.
        monkeypatch.setattr(slack_mod, "MAX_CATCHUP_MESSAGES", 3)
        base = time.time() - 60
        frontend._active_channels = {"C1": str(base)}
        pages = [
            {
                "messages": [
                    {"ts": str(base + 2 * i + 2)},
                    {"ts": str(base + 2 * i + 1)},
                ],
                "response_metadata": {"next_cursor": f"page{i + 2}"},
            }
            for i in range(3)
        ]
        frontend._app.client.conversations_history = AsyncMock(side_effect=pages)
        with patch.object(frontend, "_ingest_event", new_callable=AsyncMock) as ingest:
            await frontend._catchup()

        assert frontend._app.client.conversations_history.await_count == 2
        assert [call.args[0]["ts"] for call in ingest.await_args_list] == [
            str(base + 1),
            str(base + 2),
            str(base + 3),
        ]
        assert frontend._active_channels["C1"] == str(base + 3)

    async def test_positions_outside_the_window_are_not_scanned(self, frontend):
        stale = str(time.time() - 25 * 3600)
        frontend._active_channels = {"C1": stale}
        frontend._active_threads = {("C1", "50.0"): stale}
        frontend._app.client.conversations_replies = AsyncMock()

        await frontend._catchup()

        frontend._app.client.conversations_history.assert_not_awaited()
        frontend._app.client.conversations_replies.assert_not_awaited()
        assert frontend._active_channels == {}
        assert frontend._active_threads == {}

    async def test_a_failed_catchup_task_is_logged(self, frontend, caplog):
        frontend._on_hello = AsyncMock(side_effect=RuntimeError("scan broke"))
        with caplog.at_level(logging.ERROR):
            await frontend._on_socket_message(None, {"type": "hello"}, "")
            with contextlib.suppress(RuntimeError):
                await frontend._hello_task
            await asyncio.sleep(0)

        assert "catch-up failed" in caplog.text
        assert "scan broke" in caplog.text

    async def test_stop_cancels_a_running_catchup(self, frontend):
        never = asyncio.Event()

        async def hang(_event, _say):
            await never.wait()

        frontend._on_hello = hang
        frontend._handler = None
        await frontend._on_socket_message(None, {"type": "hello"}, "")
        await asyncio.sleep(0)

        await frontend.stop()

        assert frontend._hello_task.cancelled()


NOT_COUNTED_DUPLICATE = "This press was not counted: it repeats an earlier press."
NOT_COUNTED_UNRECORDED = "This press was passed on, but it may not have been recorded."


async def _yield(*args, **kwargs):
    """An awaited Slack call or dispatch that really suspends, so two presses
    started together interleave the way they would on a live event loop."""
    await asyncio.sleep(0)
    await asyncio.sleep(0)


class TestButtonPressLedger:
    """Tap provenance: one durable ledger line per counted press, one retired block
    per press, and one structured log line per drop."""

    @staticmethod
    def _press(
        *,
        block_id: str = "menu-a",
        blocks: tuple[str, ...] = ("menu-a",),
        label: str = "alpha?",
        user_id: str = "U_ALLOWED",
        message_ts: str = "99.1",
        action_ts: str = "100.2",
    ) -> dict:
        actions_blocks = [
            {
                "type": "actions",
                "block_id": bid,
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": lbl},
                        "action_id": f"cotf-sugg:{i}",
                        "value": f"{bid}:{i}",
                    }
                    for i, lbl in enumerate(["alpha?", "beta?"])
                ],
            }
            for bid in blocks
        ]
        return {
            "type": "block_actions",
            "team": {"id": "T1"},
            "api_app_id": "A1",
            "user": {"id": user_id, "name": "hoss"},
            "channel": {"id": "C1"},
            "response_url": "https://hooks.slack.com/actions/9",
            "message": {
                "ts": message_ts,
                "thread_ts": "t1",
                "user": "U_SELF",
                "bot_id": "B1",
                "text": "hello",
                "blocks": [
                    {
                        "type": "section",
                        "block_id": "body",
                        "text": {"type": "mrkdwn", "text": "hello"},
                    },
                    *actions_blocks,
                ],
            },
            "actions": [
                {
                    "action_id": "cotf-sugg:0",
                    "block_id": block_id,
                    "value": f"{block_id}:0",
                    "action_ts": action_ts,
                    "text": {"type": "plain_text", "text": label},
                }
            ],
        }

    @staticmethod
    def _ledger_path():
        return slack_mod.DATA_DIR / "state" / "slack.button-presses.jsonl"

    def _lines(self) -> list[dict]:
        path = self._ledger_path()
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    @pytest.fixture(autouse=True)
    def _wired(self, frontend):
        frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
        frontend._app.client.chat_update = AsyncMock()
        frontend._respond_ephemeral = AsyncMock()

    @staticmethod
    def _drops(caplog, reason: str) -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith(f"(button {reason}) ")
        ]

    async def test_a_press_writes_one_ledger_line_before_dispatch(self, frontend):
        seen: list[list[dict]] = []
        frontend._on_message.side_effect = lambda *a, **k: seen.append(self._lines())

        await frontend._on_suggestion_action(self._press())

        assert len(seen) == 1 and len(seen[0]) == 1, seen
        line = seen[0][0]
        assert line["v"] == 1
        assert line["press_id"]
        assert line["recorded_at"].endswith("+00:00")
        assert {k: line[k] for k in line if k not in ("press_id", "recorded_at")} == {
            "v": 1,
            "action_ts": "100.2",
            "team_id": "T1",
            "api_app_id": "A1",
            "user_id": "U_ALLOWED",
            "display": "hoss",
            "channel": "C1",
            "message_ts": "99.1",
            "thread_ts": "t1",
            "message_user": "U_SELF",
            "message_bot_id": "B1",
            "block_id": "menu-a",
            "action_id": "cotf-sugg:0",
            "value": "menu-a:0",
            "label": "alpha?",
        }

    async def test_the_agent_is_given_the_recorded_press(self, frontend):
        await frontend._on_suggestion_action(self._press())

        [line] = self._lines()
        kwargs = frontend._on_message.await_args.kwargs
        assert kwargs == {
            "press": ButtonPress(
                press_id=line["press_id"],
                user="U_ALLOWED",
                display="hoss",
                channel_id="C1",
                thread_ts="t1",
                menu_ts="99.1",
                pressed_ts="100.2",
                label="alpha?",
            )
        }

    async def test_an_unrecorded_press_is_not_vouched_for(self, frontend):
        with patch.object(frontend, "_record_press", return_value=False):
            await frontend._on_suggestion_action(self._press())
        assert frontend._on_message.await_args.kwargs == {"press": None}

    async def test_the_presser_comes_from_the_payload_user(self, frontend):
        # The menu is ours (its bot_id is this app's), but neither the
        # message author nor the bot is the presser: the ledger names the
        # payload user who tapped.
        frontend._own_bot_id = "B1"
        body = self._press()
        body["message"]["user"] = "U_SOMEONE_ELSE"
        await frontend._on_suggestion_action(body)
        assert self._lines()[0]["user_id"] == "U_ALLOWED"
        assert self._lines()[0]["message_user"] == "U_SOMEONE_ELSE"

    async def test_a_disallowed_presser_writes_no_line(self, frontend):
        await frontend._on_suggestion_action(self._press(user_id="U_STRANGER"))
        assert self._lines() == []
        frontend._on_message.assert_not_awaited()

    async def test_a_press_needs_no_config_key(self, frontend, operator_settings):
        operator_settings.write_text("")
        await frontend._on_suggestion_action(self._press())
        assert len(self._lines()) == 1

    async def test_a_second_press_on_the_same_block_is_a_duplicate(
        self, frontend, caplog
    ):
        frontend._app.client.chat_update = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "message_not_found"})
        )
        await frontend._on_suggestion_action(self._press())
        with caplog.at_level(logging.INFO):
            await frontend._on_suggestion_action(self._press(action_ts="100.9"))

        assert len(self._lines()) == 1
        frontend._on_message.assert_awaited_once()
        assert self._drops(caplog, "duplicate") == [
            "(button duplicate) [channel: C1] [menu-ts: 99.1] [block-id: menu-a] "
            "[action-ts: 100.9] [user: U_ALLOWED]"
        ]
        frontend._respond_ephemeral.assert_awaited_once_with(
            "https://hooks.slack.com/actions/9", NOT_COUNTED_DUPLICATE
        )

    async def test_a_duplicate_after_a_restart_is_dropped(self, frontend, caplog):
        await frontend._on_suggestion_action(self._press())
        # A restart empties the in-memory spent set and the cached ledger reader;
        # the ledger file is what remembers the press.
        frontend._spent_menus.clear()
        frontend._press_ledger_cache = None
        with caplog.at_level(logging.INFO):
            await frontend._on_suggestion_action(self._press())

        frontend._on_message.assert_awaited_once()
        assert len(self._lines()) == 1
        assert len(self._drops(caplog, "duplicate")) == 1

    async def test_a_duplicate_after_the_spent_cap_evicted_it_is_dropped(
        self, frontend
    ):
        await frontend._on_suggestion_action(self._press())
        for i in range(slack_mod.SUGGESTION_SPENT_CAP + 1):
            frontend._spent_menus[(f"C{i}", "1.0", "b")] = None
            if len(frontend._spent_menus) > slack_mod.SUGGESTION_SPENT_CAP:
                frontend._spent_menus.pop(next(iter(frontend._spent_menus)))
        assert ("C1", "99.1", "menu-a") not in frontend._spent_menus

        await frontend._on_suggestion_action(self._press())

        frontend._on_message.assert_awaited_once()
        assert len(self._lines()) == 1

    async def test_two_presses_in_the_same_tick_write_one_line(self, frontend):
        frontend._app.client.chat_update = AsyncMock(side_effect=_yield)
        frontend._on_message.side_effect = _yield
        frontend._respond_ephemeral = AsyncMock(side_effect=_yield)
        await asyncio.gather(
            frontend._on_suggestion_action(self._press()),
            frontend._on_suggestion_action(self._press(action_ts="100.3")),
        )
        assert len(self._lines()) == 1
        frontend._on_message.assert_awaited_once()

    async def test_two_presses_in_the_same_tick_dispatch_once_without_a_ledger(
        self, frontend
    ):
        # With the ledger write failing, the in-memory spent mark is the only
        # guard left, so it must be taken before the first suspension.
        self._ledger_path().parent.mkdir(parents=True, exist_ok=True)
        self._ledger_path().mkdir()
        frontend._app.client.chat_update = AsyncMock(side_effect=_yield)
        frontend._on_message.side_effect = _yield
        frontend._respond_ephemeral = AsyncMock(side_effect=_yield)
        await asyncio.gather(
            frontend._on_suggestion_action(self._press()),
            frontend._on_suggestion_action(self._press(action_ts="100.3")),
        )
        frontend._on_message.assert_awaited_once()

    async def test_two_presses_on_an_unregistered_thread_write_one_line(self, frontend):
        # After a restart or a cap eviction the thread is registered on the
        # press, and that registration suspends between the spent mark and the
        # ledger append: the mark must already be taken when it does.
        frontend._sessions.clear()
        frontend._workspace_names.clear()

        async def enter(*args, **kwargs):
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        frontend._enter_command_session = enter
        frontend._app.client.chat_update = AsyncMock(side_effect=_yield)
        frontend._on_message.side_effect = _yield
        frontend._respond_ephemeral = AsyncMock(side_effect=_yield)
        await asyncio.gather(
            frontend._on_suggestion_action(self._press()),
            frontend._on_suggestion_action(self._press(action_ts="100.3")),
        )
        assert len(self._lines()) == 1
        frontend._on_message.assert_awaited_once()

    async def test_a_duplicate_is_refused_before_any_session_setup(self, frontend):
        # The duplicate check comes ahead of everything: a refused re-press must
        # not register a thread or ask Slack about it.
        frontend._sessions.clear()
        frontend._workspace_names.clear()
        entered: list[str] = []

        async def enter(channel, *args, **kwargs):
            entered.append(channel)

        frontend._enter_command_session = enter
        await frontend._on_suggestion_action(self._press())
        await frontend._on_suggestion_action(self._press(action_ts="100.3"))
        assert entered == ["C1"]
        frontend._on_message.assert_awaited_once()

    async def test_the_press_dispatches_right_after_the_append_and_retires_last(
        self, frontend
    ):
        order: list[str] = []
        ledger = frontend._press_ledger
        real_append = ledger.append

        def append(record):
            order.append("append")
            real_append(record)

        async def enter(*args, **kwargs):
            order.append("session")

        async def dispatch(*args, **kwargs):
            order.append("dispatch")

        async def retire(**kwargs):
            order.append("retire")

        ledger.append = append
        frontend._sessions.clear()
        frontend._enter_command_session = enter
        frontend._on_message.side_effect = dispatch
        frontend._app.client.chat_update = AsyncMock(side_effect=retire)

        await frontend._on_suggestion_action(self._press())

        assert order == ["session", "append", "dispatch", "retire"]

    async def test_only_the_pressed_block_retires(self, frontend):
        body = self._press(block_id="menu-a", blocks=("menu-a", "menu-b"))
        await frontend._on_suggestion_action(body)

        blocks = frontend._app.client.chat_update.await_args.kwargs["blocks"]
        assert [b["type"] for b in blocks] == ["section", "context", "actions"]
        assert blocks[1]["block_id"] == "cotf-retired:menu-a"
        assert blocks[1]["elements"][0]["text"] == "✓ alpha? (hoss)"
        assert blocks[2]["block_id"] == "menu-b"

    async def test_the_other_block_on_the_same_message_still_works(self, frontend):
        await frontend._on_suggestion_action(
            self._press(block_id="menu-a", blocks=("menu-a", "menu-b"))
        )
        await frontend._on_suggestion_action(
            self._press(block_id="menu-b", blocks=("menu-a", "menu-b"), label="beta?")
        )
        assert frontend._on_message.await_count == 2
        assert [line["block_id"] for line in self._lines()] == ["menu-a", "menu-b"]

    async def test_a_press_whose_block_is_missing_retires_nothing(
        self, frontend, caplog
    ):
        # Retiring every menu would put a false check on menus nobody answered.
        body = self._press(block_id="menu-gone", blocks=("menu-a", "menu-b"))
        with caplog.at_level(logging.INFO):
            await frontend._on_suggestion_action(body)
        frontend._app.client.chat_update.assert_not_awaited()
        assert len(self._drops(caplog, "retire-failed")) == 1
        frontend._on_message.assert_awaited_once()

    async def test_a_press_without_a_message_records_no_line(self, frontend, caplog):
        body = self._press()
        del body["message"]
        with caplog.at_level(logging.INFO):
            await frontend._on_suggestion_action(body)
            await frontend._on_suggestion_action(body)
        assert self._lines() == []
        assert len(self._drops(caplog, "ledger-write-failed")) == 2

    async def test_a_ledger_write_failure_still_dispatches(self, frontend, caplog):
        self._ledger_path().parent.mkdir(parents=True, exist_ok=True)
        self._ledger_path().mkdir()
        with caplog.at_level(logging.INFO):
            await frontend._on_suggestion_action(self._press())

        frontend._on_message.assert_awaited_once()
        assert "press ledger: could not record press" in caplog.text
        assert self._drops(caplog, "ledger-write-failed") == [
            "(button ledger-write-failed) [channel: C1] [menu-ts: 99.1] "
            "[block-id: menu-a] [action-ts: 100.2] [user: U_ALLOWED]"
        ]
        frontend._respond_ephemeral.assert_awaited_once_with(
            "https://hooks.slack.com/actions/9", NOT_COUNTED_UNRECORDED
        )

    async def test_an_unrecorded_press_never_shows_a_check(self, frontend):
        self._ledger_path().parent.mkdir(parents=True, exist_ok=True)
        self._ledger_path().mkdir()
        await frontend._on_suggestion_action(self._press())
        blocks = frontend._app.client.chat_update.await_args.kwargs["blocks"]
        status = next(b for b in blocks if b["type"] == "context")
        assert status["elements"][0]["text"] == "⚠ alpha? (hoss) — not recorded"
        assert status["block_id"] == "cotf-retired:menu-a"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root is never refused a read")
    async def test_an_unreadable_unwritable_ledger_withdraws_the_marker(self, frontend):
        # The combined case: with mode 000 the append fails too, so this passes
        # even without the read-path withdrawal. The next test, whose append
        # lands, is the one that proves the read path on its own.
        frontend._open_press_ledger()
        marker = self._ledger_path().parent / "slack.button-presses.marker.json"
        assert marker.exists()
        self._ledger_path().chmod(0o000)
        try:
            await frontend._on_suggestion_action(self._press())
            assert not frontend._press_ledger.has(("C1", "99.1", "menu-a"))
        finally:
            self._ledger_path().chmod(0o600)
        assert not marker.exists()

    async def test_a_read_failure_withdraws_the_marker_even_if_the_append_lands(
        self, frontend
    ):
        # Duplicate protection is off while the ledger cannot be read, so the
        # marker must go on the read failure itself, not wait for an append to
        # fail too.
        frontend._open_press_ledger()
        marker = self._ledger_path().parent / "slack.button-presses.marker.json"
        ledger = frontend._press_ledger
        ledger.path = self._ledger_path().parent
        appended: list[dict] = []
        ledger.append = appended.append
        await frontend._on_suggestion_action(self._press())
        assert len(appended) == 1
        assert ledger.read_failed
        assert not marker.exists()
        frontend._on_message.assert_awaited_once()

    async def test_a_readable_ledger_keeps_the_marker(self, frontend):
        frontend._open_press_ledger()
        marker = self._ledger_path().parent / "slack.button-presses.marker.json"
        await frontend._on_suggestion_action(self._press())
        assert marker.exists()
        assert len(self._lines()) == 1

    async def test_a_press_without_action_ts_leaves_the_marker(self, frontend):
        # One malformed payload is a defect of that payload, not of the ledger,
        # so it must not switch the marker off for every later press.
        frontend._open_press_ledger()
        marker = self._ledger_path().parent / "slack.button-presses.marker.json"
        await frontend._on_suggestion_action(self._press(action_ts=""))
        assert marker.exists()
        assert self._lines() == []

    async def test_a_failed_append_withdraws_the_marker(self, frontend):
        frontend._open_press_ledger()
        marker = self._ledger_path().parent / "slack.button-presses.marker.json"
        assert marker.exists()
        self._ledger_path().unlink()
        self._ledger_path().mkdir()
        await frontend._on_suggestion_action(self._press())
        assert not marker.exists()
        frontend._on_message.assert_awaited_once()

    async def test_a_press_without_action_ts_is_a_ledger_write_failure(
        self, frontend, caplog
    ):
        with caplog.at_level(logging.INFO):
            await frontend._on_suggestion_action(self._press(action_ts=""))
        assert self._lines() == []
        assert len(self._drops(caplog, "ledger-write-failed")) == 1
        frontend._on_message.assert_awaited_once()

    async def test_a_retire_failure_logs_a_drop_line_and_dispatches(
        self, frontend, caplog
    ):
        frontend._app.client.chat_update = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "message_not_found"})
        )
        with caplog.at_level(logging.INFO):
            await frontend._on_suggestion_action(self._press())

        frontend._on_message.assert_awaited_once()
        assert len(self._lines()) == 1
        assert self._drops(caplog, "retire-failed") == [
            "(button retire-failed) [channel: C1] [menu-ts: 99.1] "
            "[block-id: menu-a] [action-ts: 100.2] [user: U_ALLOWED]"
        ]
        frontend._respond_ephemeral.assert_not_awaited()

    async def test_an_incomplete_payload_is_a_retire_failure(self, frontend, caplog):
        body = self._press()
        del body["message"]["blocks"]
        with caplog.at_level(logging.INFO):
            await frontend._on_suggestion_action(body)
        assert len(self._drops(caplog, "retire-failed")) == 1
        frontend._on_message.assert_awaited_once()

    async def test_no_drop_posts_a_thread_notice(self, frontend):
        frontend._app.client.chat_update = AsyncMock(
            side_effect=SlackApiError("nope", {"error": "message_not_found"})
        )
        frontend._app.client.chat_postMessage.reset_mock()
        await frontend._on_suggestion_action(self._press())
        await frontend._on_suggestion_action(self._press())
        frontend._app.client.chat_postMessage.assert_not_awaited()

    async def test_the_counted_press_keeps_its_button_log_line(self, frontend, caplog):
        with caplog.at_level(logging.INFO, logger="claude_on_the_fly.slack"):
            await frontend._on_suggestion_action(self._press())
        assert (
            'slack C1/t1: [from-id: U_ALLOWED] [display: "hoss"] [menu-ts: 99.1] '
            "alpha? (button)"
        ) in [r.getMessage() for r in caplog.records]


class TestPressLedgerAtStart:
    """The ledger exists from the first start of a press-recording bridge, and a
    marker beside it names the process that is recording."""

    @staticmethod
    def _state():
        return slack_mod.DATA_DIR / "state"

    async def _start(self, frontend):
        with patch("claude_on_the_fly.slack.AsyncSocketModeHandler") as handler_cls:
            handler_cls.return_value.start_async = AsyncMock()
            await frontend.start(AsyncMock())

    async def test_start_creates_the_ledger_and_the_marker(self, frontend):
        await self._start(frontend)
        assert (self._state() / "slack.button-presses.jsonl").read_text() == ""
        marker = json.loads(
            (self._state() / "slack.button-presses.marker.json").read_text()
        )
        assert marker["pid"] == os.getpid()
        assert marker["ledger"] == "slack.button-presses.jsonl"

    async def test_start_keeps_the_presses_already_recorded(self, frontend):
        self._state().mkdir(parents=True)
        (self._state() / "slack.button-presses.jsonl").write_text('{"v": 1}\n')
        await self._start(frontend)
        assert (
            self._state() / "slack.button-presses.jsonl"
        ).read_text() == '{"v": 1}\n'

    async def test_an_unwritable_state_dir_is_logged_and_start_goes_on(
        self, frontend, caplog
    ):
        slack_mod.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._state().write_text("not a directory")
        with caplog.at_level(logging.ERROR):
            await self._start(frontend)
        assert "press ledger: cannot open" in caplog.text
        frontend._handler.start_async.assert_awaited_once()

    async def test_no_ps_means_no_marker_but_presses_are_still_recorded(
        self, frontend, caplog, monkeypatch
    ):
        def no_ps(*args, **kwargs):
            raise FileNotFoundError("ps")

        monkeypatch.setattr(slack_mod.button_presses.subprocess, "run", no_ps)
        with caplog.at_level(logging.ERROR):
            await self._start(frontend)
        assert (self._state() / "slack.button-presses.jsonl").exists()
        assert not (self._state() / "slack.button-presses.marker.json").exists()
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any(
            "`ps`" in e and "no marker written" in e and "still recorded" in e
            for e in errors
        ), errors

    async def test_a_marker_failure_not_from_ps_gives_the_real_error(
        self, frontend, caplog, monkeypatch
    ):
        def full(*args, **kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(slack_mod.button_presses, "write_marker", full)
        with caplog.at_level(logging.ERROR):
            await self._start(frontend)
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any(
            "No space left on device" in e and "no marker written" in e for e in errors
        ), errors
        assert not any("`ps`" in e for e in errors), errors

    async def test_no_marker_when_the_ledger_cannot_be_made(self, frontend):
        self._state().mkdir(parents=True)
        (self._state() / "slack.button-presses.jsonl").mkdir()
        await self._start(frontend)
        assert not (self._state() / "slack.button-presses.marker.json").exists()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root is never refused a write")
    async def test_a_read_only_ledger_fails_at_start_and_drops_the_old_marker(
        self, frontend, caplog
    ):
        self._state().mkdir(parents=True)
        ledger = self._state() / "slack.button-presses.jsonl"
        ledger.write_text("")
        ledger.chmod(0o400)
        marker = self._state() / "slack.button-presses.marker.json"
        marker.write_text('{"pid": 1}')
        try:
            with caplog.at_level(logging.ERROR):
                await self._start(frontend)
        finally:
            ledger.chmod(0o600)
        assert not marker.exists()
        assert "press ledger: cannot open" in caplog.text


class TestRespondEphemeral:
    """A short line only the presser sees, through the interaction's response_url."""

    _mock_aiohttp = staticmethod(TestDeleteEphemeral._mock_aiohttp)

    async def test_posts_an_ephemeral_that_keeps_the_original(self, frontend):
        mock_ctx, mock_session = self._mock_aiohttp()
        with patch(
            "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
        ):
            await frontend._respond_ephemeral(
                "https://hooks.slack.com/actions/1", "a line"
            )
        assert mock_session.post.call_args.args[0] == (
            "https://hooks.slack.com/actions/1"
        )
        assert mock_session.post.call_args.kwargs["json"] == {
            "response_type": "ephemeral",
            "replace_original": False,
            "text": "a line",
        }

    async def test_an_error_status_is_logged(self, frontend, caplog):
        mock_ctx, _ = self._mock_aiohttp(status=404, text="expired_url")
        with (
            patch(
                "claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx
            ),
            caplog.at_level("WARNING", logger="claude_on_the_fly.slack"),
        ):
            await frontend._respond_ephemeral("https://hooks.slack.com/a/1", "x")
        assert "404" in caplog.text and "expired_url" in caplog.text

    async def test_a_dead_response_url_is_logged_not_raised(self, frontend, caplog):
        with (
            patch(
                "claude_on_the_fly.slack.aiohttp.ClientSession",
                side_effect=RuntimeError("no route to host"),
            ),
            caplog.at_level("WARNING", logger="claude_on_the_fly.slack"),
        ):
            await frontend._respond_ephemeral("https://hooks.slack.com/a/1", "x")
        assert "respond_ephemeral: could not reach response_url" in caplog.text

    async def test_a_missing_response_url_is_logged(self, frontend, caplog):
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await frontend._respond_ephemeral("", "x")
        assert "respond_ephemeral: no response_url" in caplog.text


@pytest.mark.parametrize("natural", [False, True])
async def test_scoped_suggestion_round_trip(frontend, monkeypatch, tmp_path, natural):
    from types import SimpleNamespace

    from claude_on_the_fly import slack_decisions as sd

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path)
    session = _session_key("C1", "100")
    frontend._sessions[session] = ("C1", "100")
    frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "101"}
    frontend._app.client.chat_update = AsyncMock(return_value={"ok": True})
    label = "Open the runtime PR"
    spec = dict(action=label, target="repo/main", details="revision 1, no merge")
    body = f"Approval: <@U1>\n{label}\nrepo/main\nrevision 1, no merge"
    if natural:
        label = "發布草稿"
        body = "12/14 Ebisu 會議紀錄草稿已完成，請確認是否發布。"
        spec = dict(
            action=label, target="meeting thread", details="draft v1, same audience"
        )
    await frontend.send(
        session,
        Response(body=body, suggestions=["查看內容", label] if natural else [label]),
    )
    args = SimpleNamespace(
        user="U1",
        channel="C1",
        thread="100",
        menu="101",
        label=label,
        mode="status",
        evidence=None,
    )

    def decide():
        return sd.decide(state, "channel/test", args, spec)

    initial = frontend._app.client.chat_postMessage.call_args.kwargs["blocks"]
    assert not any(b["type"] == "actions" for b in initial)
    assert frontend._app.client.chat_update.call_args.kwargs["ts"] == "101"
    assert decide() == "pending"
    args.mode = "start"
    press = dict(
        v=1,
        press_id="press",
        channel="C1",
        thread_ts="100",
        message_ts="101",
        user_id="U1",
        display="test",
        label=label,
        action_ts="1700000000.1",
        recorded_at="2023-11-14T22:13:20.200000+00:00",
        message_user="U_SELF",
        message_bot_id="B1",
        action_id="cotf-sugg:1" if natural else "cotf-sugg:0",
        block_id=frontend._app.client.chat_update.call_args.kwargs["blocks"][-1][
            "block_id"
        ],
    )
    marker = dict(
        v=1,
        pid=1,
        ledger=sd.bridge.LEDGER_NAME,
        process_started_at="start",
        written_at="1970-01-01T00:00:01+00:00",
    )
    (state / sd.bridge.MARKER_NAME).write_text(json.dumps(marker))
    (state / sd.bridge.LEDGER_NAME).write_text(json.dumps(press))
    monkeypatch.setattr(sd.bridge, "process_started_at", lambda pid: "start")
    turn = dict(
        phase="dispatched",
        compact=False,
        replays=0,
        source_event=None,
        turn_id="1700000000300000000-abcd1234",
        recorded_at=1700000030,
        text='[from-id: U1] [display: "test"] ' + label,
        route=dict(
            channel="C1",
            thread_ts="100",
            message_ts="101",
            workspace=dict(name="channel/test"),
        ),
    )
    journal = state / "slack.turns.json"
    journal.write_text(json.dumps([turn]))
    with patch.object(sd.time, "time", return_value=1700001801):
        assert decide() is None
    with patch.object(sd.time, "time", return_value=1700000040):
        for name in ("user", "channel", "thread", "menu", "label"):
            with patch.object(args, name, "other"):
                assert decide() is None
        if not natural:
            assert (
                sd.decide(state, "channel/test", args, {**spec, "target": "other"})
                is None
            )
        (state / sd.bridge.LEDGER_NAME).write_text(
            json.dumps({**press, "block_id": "wrong"})
        )
        assert decide() is None
        (state / sd.bridge.LEDGER_NAME).write_text(json.dumps(press))
        journal.write_text(json.dumps([{**turn, "replays": 1}]))
        assert decide() is None
        journal.write_text(json.dumps([turn]))
        assert decide() == "execution started"
        assert decide() is None
        args.mode = "completed"
        args.evidence = "verified"
        assert decide() == "completed"
        args.mode = "corrected"
        args.evidence = "same message, formatting verified"
        for field in ("target", "details"):
            assert (
                sd.decide(state, "channel/test", args, {**spec, field: "other"}) is None
            )
        assert decide() == "corrected"
        assert decide() is None
        args.mode = "start"
        assert decide() is None
    args.menu = "102"
    assert decide() is None
    frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "102"}
    await frontend.send(session, Response(body=body, suggestions=[label]))
    args.mode = "withdrawn"
    assert decide() == "withdrawn"
    args.mode = "start"
    assert decide() is None


async def test_no_buttons_in_fallback_dm(frontend):
    frontend._session_sender_ids[1] = "U_ALLOWED"
    frontend._app.client.conversations_open = AsyncMock(
        return_value={"channel": {"id": "D1"}}
    )
    frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "101"}
    await frontend._fallback_dm(
        1, Response(body="Draft", suggestions=["Publish"]), "C1", "error"
    )
    assert all(
        b["type"] != "actions"
        for b in frontend._app.client.chat_postMessage.call_args.kwargs["blocks"]
    )


async def test_no_approval_button_when_registration_fails(frontend, monkeypatch):
    frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "101"}
    frontend._app.client.chat_update = AsyncMock()
    monkeypatch.setattr(slack_mod.slack_decisions, "register", lambda *a: False)
    body = "Approval: <@U1>\nPublish\nTarget\nDetails"
    text, blocks = slack_mod._reply_messages(
        body, Response(body=body, suggestions=["Publish"])
    )[0]
    assert (
        await frontend._post_reply_part("C1", "100", text, blocks, 1, 1)
        == "approval_registration_failed"
    )
    frontend._app.client.chat_update.assert_not_called()
    assert not any(
        b["type"] == "actions"
        for b in frontend._app.client.chat_postMessage.call_args.kwargs["blocks"]
    )


# ---------------------------------------------------------------------------
# silent_senders: heard, never answered
# ---------------------------------------------------------------------------


class TestSilentSendersAreHeardNotAnswered:
    """A silent sender's plain message runs a turn whose reply is not posted.
    Everything else they can send is dropped where it enters: no post, no
    orchestrator call, no turn."""

    @pytest.fixture(autouse=True)
    def _clear_sender_env(self, monkeypatch):
        # The trigger and the sender lists resolve per instance from the
        # environment, so a real value in the developer's shell would otherwise
        # decide what this class tests.
        monkeypatch.delenv("SLACK_JOB_COMMAND", raising=False)
        monkeypatch.delenv("SLACK_SILENT_SENDER_IDS", raising=False)

    @staticmethod
    def _frontend(silent: set[str], queue=None):
        with patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls:
            mock_app = MagicMock()
            mock_app.client = MagicMock()
            for name in (
                "chat_postMessage",
                "chat_postEphemeral",
                "chat_update",
                "reactions_add",
                "reactions_remove",
                "views_open",
                "conversations_replies",
            ):
                setattr(
                    mock_app.client,
                    name,
                    AsyncMock(return_value={"ok": True, "ts": "n.0"}),
                )
            mock_app.client.users_info = AsyncMock(
                return_value={"user": {"name": "testuser"}}
            )
            mock_app.client.conversations_info = AsyncMock(
                return_value={
                    "channel": {
                        "name": "general",
                        "is_mpim": False,
                        "is_private": False,
                    }
                }
            )
            mock_app.client.conversations_members = AsyncMock()
            mock_app.client.conversations_history = AsyncMock(
                return_value={"messages": []}
            )
            mock_app_cls.return_value = mock_app
            fe = SlackFrontend(
                "xapp-tok",
                "xoxp-tok",
                "U_SELF",
                allowed_user_ids={"U_ALLOWED", "U_LOUD"},
                silent_sender_ids=silent,
                job_command="$job",
                job_queue=queue if queue is not None else _FakeJobQueue(),
            )
            fe._on_message = AsyncMock()
            return fe

    @staticmethod
    def _orchestrator() -> MagicMock:
        orch = MagicMock()
        orch.abort = AsyncMock(return_value=True)
        orch.on_compact = AsyncMock()
        orch.on_model = MagicMock(return_value="pinned")
        orch.note_handler_failure = AsyncMock()
        return orch

    @staticmethod
    def _posts(fe) -> int:
        client = fe._app.client
        return (
            client.chat_postMessage.await_count
            + client.chat_postEphemeral.await_count
            + client.chat_update.await_count
        )

    @staticmethod
    def _dm(ts: str, text: str, user: str = "U_ALLOWED") -> dict:
        return {
            "ts": ts,
            "text": text,
            "channel": "D1",
            "channel_type": "im",
            "user": user,
        }

    @pytest.mark.parametrize(
        "text",
        [
            "$stop",
            "$compact",
            "$model",
            "$model opus",
            "$job",
            "$job summarize the incident",
            "$continue",
            "$continue and then this",
        ],
    )
    async def test_a_command_is_dropped_at_intake(self, text):
        queue = _FakeJobQueue()
        fe = self._frontend({"U_ALLOWED"}, queue)
        orch = self._orchestrator()
        fe._orchestrator = orch
        session_id = _session_key("D1", "9.0")
        fe._reply_counts[session_id] = 3

        with patch.object(
            fe, "_record_watermark", wraps=fe._record_watermark
        ) as watermark:
            await fe._ingest_event(self._dm("9.0", text))

        assert self._posts(fe) == 0
        # Marked as read, so a reconnect does not fetch the command again.
        watermark.assert_called_once_with("D1", "9.0", "im", "9.0")
        # Health bookkeeping after every handled event is not a command.
        called = [c[0] for c in orch.mock_calls if c[0] != "note_handler_success"]
        assert called == []
        assert queue.jobs == []
        fe._on_message.assert_not_awaited()
        assert not fe._pending_msg
        # `$continue <text>` goes whole: no reset, and the text does not run.
        assert fe._reply_counts[session_id] == 3
        assert "9.0" in fe._processed_ts

    @pytest.mark.parametrize(
        "text",
        [
            "$stop now",
            "$compactness",
            "$modeling",
            "$jobs",
            "$STOP",
            "$continue\nmore",
        ],
    )
    async def test_text_that_only_looks_like_a_command_still_runs(self, text):
        """Only what a command branch would answer is dropped. Anything else is
        a plain message, and a silent sender's plain message runs."""
        fe = self._frontend({"U_ALLOWED"})
        orch = self._orchestrator()
        fe._orchestrator = orch

        await fe._ingest_event(self._dm("9.0", text))

        fe._on_message.assert_awaited_once()
        orch.abort.assert_not_awaited()
        orch.on_compact.assert_not_awaited()
        assert list(fe._pending_reply_suppressed[_session_key("D1", "9.0")]) == [True]
        assert self._posts(fe) == 0

    @pytest.mark.parametrize("text", ["$job", "$job summarize the incident"])
    async def test_the_job_trigger_with_the_queue_off_is_plain_text(self, text):
        fe = self._frontend({"U_ALLOWED"})
        fe._job_queue = None

        await fe._ingest_event(self._dm("9.0", text))

        fe._on_message.assert_awaited_once()
        assert list(fe._pending_reply_suppressed[_session_key("D1", "9.0")]) == [True]
        assert self._posts(fe) == 0

    @pytest.mark.parametrize("user", ["U_ALLOWED", "U_LOUD"])
    async def test_a_continue_replay_that_failed_still_runs_on_retry(self, user):
        """A Continue replay that raises is kept by the failed-event store with
        the bridge's `$continue` in front of its text, and catch-up retries it
        with no original event. It is still the sender's plain message."""
        fe = self._frontend({"U_ALLOWED"})
        now = f"{time.time():.6f}"  # inside the failed-event store's window
        gated = {
            "ts": now,
            "thread_ts": "t1",
            "text": "<@U_SELF> disk is at 91%",
            "channel": "C1",
            "channel_type": "channel",
            "user": user,
        }
        real = fe._identify_session
        calls = 0

        async def fails_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient")
            return await real(*args, **kwargs)

        fe._identify_session = fails_once
        with pytest.raises(RuntimeError):
            await fe._replay_gated("C1", [gated])
        fe._on_message.assert_not_awaited()

        await fe._replay_failed_events()

        fe._on_message.assert_awaited_once()
        assert list(fe._pending_reply_suppressed[_session_key("C1", "t1")]) == [
            user == "U_ALLOWED"
        ]

    async def test_a_tagged_dm_that_reads_like_a_command_runs_live_and_replayed(
        self,
    ):
        """In a DM the bot's tag is not taken off, so `<@bot> $model opus` is a
        plain message there. Replayed by Continue it must be judged the same."""
        fe = self._frontend({"U_ALLOWED"})
        orch = self._orchestrator()
        fe._orchestrator = orch
        live = self._dm("80.0", "<@U_SELF> $model opus")

        await fe._ingest_event(dict(live))
        await fe._replay_gated("D1", [{**live, "ts": "81.0"}])

        assert fe._on_message.await_count == 2
        orch.on_model.assert_not_called()

    async def test_a_tagged_command_in_a_channel_is_dropped(self):
        fe = self._frontend({"U_ALLOWED"})
        orch = self._orchestrator()
        fe._orchestrator = orch
        event = {
            "ts": "9.0",
            "thread_ts": "t1",
            "text": "<@U_SELF> $stop",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }

        await fe._ingest_event(event)

        orch.abort.assert_not_awaited()
        assert self._posts(fe) == 0
        assert "9.0" in fe._processed_ts

    @pytest.mark.parametrize("channel,channel_type", [("C1", "channel"), ("D1", "im")])
    @pytest.mark.parametrize("text", ["<@U_SELF> $stop", "<@U_SELF> $model opus"])
    async def test_a_policy_bots_tagged_command_is_dropped(
        self, channel, channel_type, text
    ):
        """A bot policy strips the bot's tag in every channel type, DMs
        included, so the branches would see the bare command. The drop must
        judge the same stripped text."""
        with patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls:
            mock_app = MagicMock()
            mock_app.client = MagicMock()
            for name in ("chat_postMessage", "chat_postEphemeral", "chat_update"):
                setattr(
                    mock_app.client,
                    name,
                    AsyncMock(return_value={"ok": True, "ts": "n.0"}),
                )
            mock_app_cls.return_value = mock_app
            fe = SlackFrontend(
                "xapp-tok",
                "xoxp-tok",
                "U_SELF",
                allowed_user_ids={"U_ALLOWED"},
                allowed_bot_ids={"B_BOT"},
                bot_policies={"B_BOT": {"mode": "all"}},
                silent_sender_ids={"B_BOT"},
            )
        fe._on_message = AsyncMock()
        orch = self._orchestrator()
        fe._orchestrator = orch
        event = {
            "subtype": "bot_message",
            "bot_id": "B_BOT",
            "ts": "100.0",
            "text": text,
            "channel": channel,
            "channel_type": channel_type,
        }

        await fe._ingest_event(event)

        orch.abort.assert_not_awaited()
        orch.on_model.assert_not_called()
        assert self._posts(fe) == 0
        fe._on_message.assert_not_awaited()
        assert "100.0" in fe._processed_ts

    async def test_a_padded_command_is_dropped(self):
        """The parser strips the text it is given, as the branches always did."""
        fe = self._frontend({"U_ALLOWED"})
        orch = self._orchestrator()
        fe._orchestrator = orch

        await fe._ingest_event(self._dm("9.0", "  $stop  "))

        orch.abort.assert_not_awaited()
        fe._on_message.assert_not_awaited()  # a command, not a plain message
        assert self._posts(fe) == 0
        assert "9.0" in fe._processed_ts

    async def test_a_command_re_read_by_catch_up_is_dropped(self):
        """Catch-up re-ingests with `replayed=True` and no original: it is the
        sender's own text, so it is judged like a live message."""
        fe = self._frontend({"U_ALLOWED"})
        orch = self._orchestrator()
        fe._orchestrator = orch

        await fe._ingest_event(self._dm("9.0", "$stop"), replayed=True)

        orch.abort.assert_not_awaited()
        assert self._posts(fe) == 0

    async def test_the_same_command_from_a_sender_not_silent_still_runs(self):
        fe = self._frontend({"U_ALLOWED"})
        orch = self._orchestrator()
        fe._orchestrator = orch

        await fe._ingest_event(self._dm("9.0", "$stop", user="U_LOUD"))

        orch.abort.assert_awaited_once()
        fe._app.client.chat_postMessage.assert_awaited_once()

    async def test_a_plain_message_still_runs_with_its_reply_suppressed(self):
        fe = self._frontend({"U_ALLOWED"})

        await fe._ingest_event(self._dm("9.0", "disk is at 91%"))

        fe._on_message.assert_awaited_once()
        session_id = _session_key("D1", "9.0")
        assert list(fe._pending_reply_suppressed[session_id]) == [True]
        await fe.notify_start(session_id)
        await fe.send(session_id, Response(body="noted", suggestions=[]))
        fe._app.client.chat_postMessage.assert_not_awaited()

    async def test_a_gated_message_replayed_by_continue_still_runs(self):
        """`_replay_gated` puts `$continue` in front of every replay. That prefix
        is the bridge's, not the sender's, so the silent sender's plain message
        must still run when somebody else presses Continue."""
        fe = self._frontend({"U_ALLOWED"})
        gated = {
            "ts": "90.0",
            "thread_ts": "t1",
            "text": "<@U_SELF> disk is at 91%",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }

        await fe._replay_gated("C1", [gated])

        fe._on_message.assert_awaited_once()
        session_id = _session_key("C1", "t1")
        assert list(fe._pending_reply_suppressed[session_id]) == [True]

    async def test_an_untagged_message_gets_no_mention_hint(self, monkeypatch):
        monkeypatch.setattr(slack_mod, "mention_notice_seconds", lambda: 3600)
        fe = self._frontend({"U_ALLOWED"})
        session_id = _session_key("C1", "t1")
        fe._sessions[session_id] = ("C1", "t1")
        fe._mention_taggers[session_id] = {"U_ALLOWED", "U_LOUD"}
        event = {
            "ts": "t2",
            "thread_ts": "t1",
            "text": "and one more thing",
            "channel": "C1",
            "channel_type": "channel",
            "user": "U_ALLOWED",
        }

        await fe._ingest_event(event)

        assert (session_id, "U_ALLOWED") not in fe._mention_notices
        assert (session_id, "U_ALLOWED") not in fe._untagged_msgs
        # The same slip from a sender not silent is still scheduled.
        await fe._ingest_event({**event, "ts": "t3", "user": "U_LOUD"})
        assert (session_id, "U_LOUD") in fe._mention_notices
        fe._cancel_thread_mention_notices(session_id)

    async def test_over_the_soft_limit_a_silent_sender_is_gated_with_no_notice(
        self, no_notice_delay
    ):
        fe = self._frontend({"U_ALLOWED"})
        session_id = _session_key("D1", "200.0")
        fe._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        dm = {**self._dm("201.0", "another alert"), "thread_ts": "200.0"}

        await fe._ingest_event(dm)

        fe._on_message.assert_not_awaited()
        assert [e["ts"] for e in fe._gated_msgs[session_id]] == ["201.0"]
        assert session_id not in fe._gate_notices
        assert self._posts(fe) == 0

    async def test_a_pending_notice_for_someone_else_survives_a_silent_gate(
        self, no_notice_delay
    ):
        fe = self._frontend({"U_ALLOWED"})
        session_id = _session_key("C1", "t1")
        fe._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT

        def tagged(ts: str, user: str) -> dict:
            return {
                "ts": ts,
                "thread_ts": "t1",
                "text": "<@U_SELF> more",
                "channel": "C1",
                "channel_type": "channel",
                "user": user,
            }

        await fe._ingest_event(tagged("t2", "U_LOUD"))
        notice = fe._gate_notices[session_id]
        await fe._ingest_event(tagged("t3", "U_ALLOWED"))

        assert fe._gate_notices.get(session_id) is notice
        await notice
        sent = fe._app.client.chat_postEphemeral.await_args.kwargs
        assert sent["user"] == "U_LOUD"
        assert fe._app.client.chat_postEphemeral.await_count == 1

    # -- button taps ---------------------------------------------------------

    @staticmethod
    def _suggestion_tap(user_id: str) -> dict:
        return {
            "user": {"id": user_id, "name": "hoss"},
            "channel": {"id": "C1"},
            "message": {
                "ts": "99.1",
                "thread_ts": "t1",
                "text": "hello",
                "blocks": [
                    {"type": "section", "text": {"type": "mrkdwn", "text": "hello"}},
                    {
                        "type": "actions",
                        "elements": [
                            {
                                "type": "button",
                                "text": {"type": "plain_text", "text": "more?"},
                                "action_id": "cotf-sugg:0",
                            }
                        ],
                    },
                ],
            },
            "actions": [
                {
                    "action_id": "cotf-sugg:0",
                    "text": {"type": "plain_text", "text": "more?"},
                }
            ],
        }

    async def test_a_suggestion_tap_is_dropped(self):
        fe = self._frontend({"U_ALLOWED"})
        session_id = _session_key("C1", "t1")
        fe._sessions[session_id] = ("C1", "t1")

        await fe._on_suggestion_action(self._suggestion_tap("U_ALLOWED"))

        fe._on_message.assert_not_awaited()
        assert self._posts(fe) == 0  # the menu is not retired either
        assert not fe._pending_msg
        assert fe._reply_counts.get(session_id, 0) == 0
        # The menu is still live for somebody else's tap.
        assert ("C1", "99.1") not in fe._spent_menus

    async def test_a_suggestion_tap_from_a_sender_not_silent_gets_its_reply(self):
        fe = self._frontend({"U_ALLOWED"})
        session_id = _session_key("C1", "t1")
        fe._sessions[session_id] = ("C1", "t1")
        fe._workspace_names[session_id] = "channel/C1"

        await fe._on_suggestion_action(self._suggestion_tap("U_LOUD"))

        fe._on_message.assert_awaited_once()
        fe._app.client.chat_postMessage.reset_mock()
        await fe.notify_start(session_id)
        await fe.send(session_id, Response(body="here", suggestions=[]))
        fe._app.client.chat_postMessage.assert_awaited_once()

    async def test_a_continue_tap_is_dropped(self):
        fe = self._frontend({"U_ALLOWED"})
        session_id = _session_key("C1", "t1")
        fe._reply_counts[session_id] = DEFAULT_REPLY_SOFT_LIMIT
        fe._gated_msgs[session_id] = [{"ts": "90.0", "channel": "C1"}]
        fe._delete_ephemeral = AsyncMock()

        await fe._on_continue_action(
            {
                "user": {"id": "U_ALLOWED"},
                "channel": {"id": "C1"},
                "response_url": "https://hooks.slack.test/actions/1",
                "actions": [
                    {"action_id": slack_mod.CONTINUE_ACTION_ID, "value": "C1|t1"}
                ],
            }
        )

        assert fe._reply_counts[session_id] == DEFAULT_REPLY_SOFT_LIMIT
        assert session_id in fe._gated_msgs
        fe._on_message.assert_not_awaited()
        fe._delete_ephemeral.assert_not_awaited()

    async def test_a_replay_tap_is_dropped(self):
        fe = self._frontend({"U_ALLOWED"})
        session_id = _session_key("C1", "t1")
        held = [{"ts": "t2", "channel": "C1", "text": "x", "user": "U_ALLOWED"}]
        fe._untagged_msgs[(session_id, "U_ALLOWED")] = held
        fe._delete_ephemeral = AsyncMock()

        await fe._on_replay_action(
            {
                "user": {"id": "U_ALLOWED"},
                "channel": {"id": "C1"},
                "response_url": "https://hooks.slack.test/actions/1",
                "actions": [{"action_id": "x", "value": "C1|t1"}],
            }
        )

        fe._on_message.assert_not_awaited()
        assert fe._untagged_msgs[(session_id, "U_ALLOWED")] == held
        fe._delete_ephemeral.assert_not_awaited()

    async def test_an_approval_click_is_dropped(self):
        fe = self._frontend({"U_ALLOWED"})
        future = asyncio.get_running_loop().create_future()
        fe._pending_approvals["abc"] = future

        await fe._on_approval_action(
            {
                "user": {"id": "U_ALLOWED"},
                "actions": [{"action_id": "cotf-grant", "value": "abc"}],
            }
        )

        assert not future.done()

    # -- slash command, shortcut, picker -------------------------------------

    @pytest.mark.parametrize("text", ["simplify make it lean", ""])
    async def test_a_slash_command_is_acknowledged_only(self, text):
        fe = self._frontend({"U_ALLOWED"})
        ack, respond = AsyncMock(), AsyncMock()

        await fe._handle_slash_command(
            ack,
            {"text": text, "channel_id": "D1", "user_id": "U_ALLOWED"},
            {"trigger_id": "trig"},
            respond,
        )

        ack.assert_awaited_once()
        respond.assert_not_awaited()
        fe._app.client.views_open.assert_not_awaited()
        assert self._posts(fe) == 0  # no anchor
        fe._on_message.assert_not_awaited()

    async def test_a_shortcut_is_acknowledged_only(self):
        fe = self._frontend({"U_ALLOWED"})
        ack = AsyncMock()

        await fe._handle_run_skill_shortcut(
            ack,
            {
                "trigger_id": "trig",
                "channel": {"id": "D1"},
                "user": {"id": "U_ALLOWED"},
                "message": {"ts": "1.0", "thread_ts": "5.0"},
            },
        )

        ack.assert_awaited_once()
        fe._app.client.views_open.assert_not_awaited()
        fe._on_message.assert_not_awaited()

    @pytest.mark.parametrize("metadata", ["D1:U_ALLOWED", "D1:U_ALLOWED:5.0"])
    async def test_a_picker_submit_is_acknowledged_only(self, metadata):
        fe = self._frontend({"U_ALLOWED"})
        ack = AsyncMock()
        view = {
            "private_metadata": metadata,
            "state": {
                "values": {
                    "skill": {"cof_skill": {"selected_option": {"value": "simplify"}}},
                    "args": {"cof_args": {"value": "trim it"}},
                }
            },
        }

        await fe._handle_picker_submit(ack, view)

        ack.assert_awaited_once()
        assert self._posts(fe) == 0  # no anchor
        fe._on_message.assert_not_awaited()


@pytest.mark.parametrize("current", [True, False])
async def test_replay_and_markerless_work_preserve_silence(frontend, current):
    from claude_on_the_fly.orchestrator import Orchestrator
    from claude_on_the_fly.source_event import SourceEvent
    from claude_on_the_fly.turns import PendingTurn

    chat = _session_key("D1", "1.0")
    frontend._react = AsyncMock()
    frontend._unreact = AsyncMock()
    frontend._pinned_silent_sender_ids = {"U1"} if current else set()
    frontend._remember_session(chat, "D1", "1.0")
    frontend._pending_msg[chat] = deque([("D1", "2.0")])
    frontend._pending_reply_suppressed[chat] = deque([not current])
    route = frontend.route_for(chat)
    assert bool(route.get("suppress_reply")) == (not current)
    frontend._forget_session(chat)
    owner = object.__new__(Orchestrator)
    owner._frontend = frontend
    entry = PendingTurn(
        chat,
        "work",
        route,
        source_event=SourceEvent("slack", "D1", "2.0", "1.0", "work", user="U1"),
    )
    owner._restore_chat(entry)
    frontend.restore_route(chat, dict(route, message_ts="3.0", suppress_reply=False))
    await frontend.notify_unmarked_start(chat)
    await frontend.notify_complete(chat)
    await frontend.notify_start(chat)
    assert frontend._in_flight[chat] == ("D1", "2.0")
    await frontend.send(chat, Response(body="silent"))
    frontend._app.client.chat_postMessage.assert_not_awaited()
    await frontend.notify_complete(chat)
    await frontend.notify_start(chat)
    assert frontend._in_flight[chat] == ("D1", "3.0")
    assert not frontend._in_flight_reply_suppressed[chat]


async def test_a_manual_compact_queued_first_leaves_a_silent_reply_unposted(frontend):
    """`$compact` from somebody else, then a silent sender's message, in a busy
    thread: the compaction has no source message, so it must not consume the
    silent message's flag and leave that message's reply to be posted."""
    from claude_on_the_fly.orchestrator import Orchestrator

    chat = _session_key("D1", "1.0")
    frontend._react = AsyncMock()
    frontend._unreact = AsyncMock()
    frontend._remember_session(chat, "D1", "1.0")
    frontend._pending_msg[chat] = deque([("D1", "2.0")])
    frontend._pending_reply_suppressed[chat] = deque([True])
    owner = Orchestrator(frontend, "slack")

    async def run(chat_id, turn):
        if not turn.compact:
            await frontend.send(chat_id, Response(body="reply to the silent sender"))

    with patch.object(owner, "_process_with_account", side_effect=run):
        await owner.on_compact(chat)
        await owner.on_message(chat, "alert")
        await owner._running[chat]

    frontend._app.client.chat_postMessage.assert_not_awaited()
    assert not frontend._pending_msg.get(chat)


@pytest.mark.parametrize(
    "sender,still_silent,legacy,notified",
    [
        # Silent when it asked and still silent: no notice.
        ("U_SILENT", True, False, False),
        # Silent when it asked, since removed from the list: the journal
        # remembers what the turn was promised, so still no notice.
        ("U_SILENT", False, False, False),
        # A record from before the flag was journaled: the live list decides.
        ("U_SILENT", True, True, False),
        # Control: an ordinary sender's parked turn is offered back.
        ("U_ALLOWED", False, False, True),
    ],
)
async def test_a_silenced_senders_parked_turn_gets_no_notice_after_a_restart(
    frontend, tmp_path, monkeypatch, sender, still_silent, legacy, notified
):
    from dataclasses import replace

    from claude_on_the_fly import orchestrator as orchestrator_mod
    from claude_on_the_fly.orchestrator import Orchestrator, Turn
    from claude_on_the_fly.source_event import SourceEvent
    from claude_on_the_fly.turns import MAX_REPLAYS

    monkeypatch.setattr(orchestrator_mod, "DATA_DIR", tmp_path)
    monkeypatch.delenv("SLACK_SILENT_SENDER_IDS", raising=False)
    chat = _session_key("D1", "1.0")
    frontend._pinned_silent_sender_ids = {"U_SILENT"}
    frontend._remember_session(chat, "D1", "1.0")
    # What intake leaves behind for the message, then the journal record.
    frontend._pending_msg[chat] = deque([("D1", "2.0")])
    frontend._pending_reply_suppressed[chat] = deque([sender == "U_SILENT"])
    source = SourceEvent("slack", "D1", "2.0", "1.0", "alert", user=sender)
    owner = Orchestrator(frontend, "slack")
    owner._journal_turn(chat, Turn("alert", source_event=source))
    (entry,) = owner._journal.pending()
    # Replayed to its limit, so the next start parks it and offers it back.
    route = {
        k: v for k, v in entry.route.items() if not legacy or k != "suppress_reply"
    }
    owner._journal.record(replace(entry, route=route, replays=MAX_REPLAYS))

    # The restart: a fresh session table, and the operator's current list.
    frontend._forget_session(chat)
    frontend._pinned_silent_sender_ids = {"U_SILENT"} if still_silent else set()
    restarted = Orchestrator(frontend, "slack")
    assert await restarted.resume_pending() == (0, 1)

    assert [t.turn_id for t in restarted._journal.parked()] == [entry.turn_id]
    assert frontend._app.client.chat_postMessage.await_count == int(notified)
