"""Tests for claude_on_the_fly.slack forwarded-message parsing."""

from __future__ import annotations

import asyncio
import json
import re
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_on_the_fly.agent import Response
from claude_on_the_fly.slack import (
    SlackFrontend,
    _bot_policy_decision,
    _BotPolicy,
    _BotRule,
    _extract_forwards,
    _flatten_primary_content,
    _flatten_rich_elements,
    _parse_bot_policy,
    _render_attachment,
    _render_forward,
    _session_key,
    _text_from_blocks,
    _text_from_primary_blocks,
)

# ---------------------------------------------------------------------------
# _flatten_rich_elements
# ---------------------------------------------------------------------------


class TestFlattenRichElements:
    def test_plain_text(self):
        elements = [{"type": "text", "text": "hello"}]
        assert _flatten_rich_elements(elements) == "hello"

    def test_user_mention(self):
        elements = [{"type": "user", "user_id": "U123"}]
        assert _flatten_rich_elements(elements) == "<@U123>"

    def test_channel_mention(self):
        elements = [{"type": "channel", "channel_id": "C999"}]
        assert _flatten_rich_elements(elements) == "<#C999>"

    def test_link(self):
        elements = [{"type": "link", "url": "https://example.com"}]
        assert _flatten_rich_elements(elements) == "https://example.com"

    def test_mixed_sequence(self):
        elements = [
            {"type": "user", "user_id": "U011U1KUVLK"},
            {"type": "text", "text": "  for the QBO"},
        ]
        assert _flatten_rich_elements(elements) == "<@U011U1KUVLK>  for the QBO"

    def test_empty_list(self):
        assert _flatten_rich_elements([]) == ""

    def test_unknown_type_ignored(self):
        elements = [
            {"type": "text", "text": "a"},
            {"type": "emoji", "name": "wave"},
            {"type": "text", "text": "b"},
        ]
        assert _flatten_rich_elements(elements) == "ab"


# ---------------------------------------------------------------------------
# _text_from_blocks
# ---------------------------------------------------------------------------


class TestTextFromBlocks:
    def test_section_with_text(self):
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]
        assert _text_from_blocks(blocks) == "hi"

    def test_rich_text_with_nested_elements(self):
        blocks = [
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [{"type": "text", "text": "hello world"}],
                    }
                ],
            }
        ]
        assert _text_from_blocks(blocks) == "hello world"

    def test_empty_list(self):
        assert _text_from_blocks([]) == ""


# ---------------------------------------------------------------------------
# _text_from_primary_blocks
# ---------------------------------------------------------------------------


class TestTextFromPrimaryBlocks:
    def test_section_extracted(self):
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": "section body"}}
        ]
        assert _text_from_primary_blocks(blocks) == "section body"

    def test_header_extracted(self):
        blocks = [{"type": "header", "text": {"type": "plain_text", "text": "Title"}}]
        assert _text_from_primary_blocks(blocks) == "Title"

    def test_context_extracted(self):
        blocks = [
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": "footer line"},
                    {"type": "plain_text", "text": "extra"},
                ],
            }
        ]
        assert _text_from_primary_blocks(blocks) == "footer line extra"

    def test_rich_text_skipped(self):
        # rich_text duplicates event.text; explicitly excluded here.
        blocks = [
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [{"type": "text", "text": "hi"}],
                    }
                ],
            }
        ]
        assert _text_from_primary_blocks(blocks) == ""

    def test_mixed_blocks_joined(self):
        blocks = [
            {"type": "header", "text": {"type": "plain_text", "text": "Alert"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "details here"}},
        ]
        assert _text_from_primary_blocks(blocks) == "Alert\ndetails here"

    def test_empty_returns_empty(self):
        assert _text_from_primary_blocks([]) == ""


# ---------------------------------------------------------------------------
# _render_attachment
# ---------------------------------------------------------------------------


class TestRenderAttachment:
    def test_title_text_fields(self):
        att = {
            "title": "Sentry Alert",
            "text": "error in production",
            "fields": [
                {"title": "Env", "value": "prod"},
                {"title": "Count", "value": "42"},
            ],
        }
        rendered = _render_attachment(att)
        assert "Sentry Alert" in rendered
        assert "error in production" in rendered
        assert "Env: prod" in rendered
        assert "Count: 42" in rendered

    def test_field_without_title_just_value(self):
        att = {"fields": [{"value": "lonely value"}]}
        assert _render_attachment(att) == "lonely value"

    def test_pretext_first(self):
        att = {"pretext": "heads up", "title": "thing", "text": "details"}
        rendered = _render_attachment(att)
        assert rendered.index("heads up") < rendered.index("thing")
        assert rendered.index("thing") < rendered.index("details")

    def test_attachment_blocks_used_when_no_text(self):
        att = {
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "from blocks"}}
            ]
        }
        assert "from blocks" in _render_attachment(att)

    def test_empty_attachment_returns_empty(self):
        assert _render_attachment({}) == ""


# ---------------------------------------------------------------------------
# _flatten_primary_content
# ---------------------------------------------------------------------------


class TestFlattenPrimaryContent:
    def test_app_post_with_blocks_only(self):
        event = {
            "text": "GitHub",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": "PR #42"}},
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "opened by alice"},
                },
            ],
        }
        content = _flatten_primary_content(event)
        assert "PR #42" in content
        assert "opened by alice" in content

    def test_non_forward_attachment_extracted(self):
        event = {
            "attachments": [
                {"title": "preview title", "text": "preview body"},
            ],
        }
        content = _flatten_primary_content(event)
        assert "preview title" in content
        assert "preview body" in content

    def test_forward_attachment_skipped(self):
        # Already handled by _extract_forwards; must not duplicate here.
        event = {
            "attachments": [
                {
                    "is_msg_unfurl": True,
                    "channel_id": "C1",
                    "ts": "1.2",
                    "text": "forwarded body",
                }
            ],
        }
        assert _flatten_primary_content(event) == ""

    def test_attachment_with_channel_ref_skipped(self):
        event = {
            "attachments": [{"channel_id": "C1", "ts": "1.2", "text": "ref body"}],
        }
        assert _flatten_primary_content(event) == ""

    def test_rich_text_block_does_not_duplicate(self):
        event = {
            "text": "hi there",
            "blocks": [
                {
                    "type": "rich_text",
                    "elements": [
                        {
                            "type": "rich_text_section",
                            "elements": [{"type": "text", "text": "hi there"}],
                        }
                    ],
                }
            ],
        }
        assert _flatten_primary_content(event) == ""

    def test_empty_event_returns_empty(self):
        assert _flatten_primary_content({}) == ""

    def test_mixed_blocks_and_attachments(self):
        event = {
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "block A"}},
            ],
            "attachments": [
                {"title": "att title", "text": "att body"},
            ],
        }
        content = _flatten_primary_content(event)
        assert "block A" in content
        assert "att title" in content
        assert "att body" in content


# ---------------------------------------------------------------------------
# _extract_forwards
# ---------------------------------------------------------------------------


CHOPIN_EVENT = {
    "type": "message",
    "user": "U03DXM5L8KX",
    "text": "Help…",
    "channel": "D0AMMU8BJSY",
    "channel_type": "im",
    "ts": "1776700000.000000",
    "attachments": [
        {
            "is_msg_unfurl": True,
            "channel_id": "C08M9HWQWV8",
            "channel_name": "soln-quickbooks",
            "author_name": "Linda C",
            "author_id": "U0366MHRX39",
            "text": (
                "<@U011U1KUVLK>  for the QBO, could you advise if we would be "
                "proposing the new pricing for AGFUS( Atlantic) or do we need "
                "another separate discussion?"
            ),
            "ts": "1776404384.245429",
        }
    ],
}


class TestExtractForwards:
    def test_shape_a_attachment_unfurl(self):
        forwards = _extract_forwards(CHOPIN_EVENT)
        assert len(forwards) == 1
        fwd = forwards[0]
        assert fwd["channel_id"] == "C08M9HWQWV8"
        assert fwd["channel_name"] == "soln-quickbooks"
        assert fwd["ts"] == "1776404384.245429"
        assert fwd["author_name"] == "Linda C"
        assert fwd["author_id"] == "U0366MHRX39"
        assert "AGFUS" in fwd["text"]

    def test_shape_b_rich_text_quote(self):
        event = {
            "text": "what do you think?",
            "blocks": [
                {
                    "type": "rich_text",
                    "elements": [
                        {
                            "type": "rich_text_quote",
                            "elements": [
                                {"type": "text", "text": "the quoted body"},
                            ],
                        }
                    ],
                }
            ],
        }
        forwards = _extract_forwards(event)
        assert len(forwards) == 1
        assert forwards[0]["text"] == "the quoted body"
        # shape B has no channel_id/ts, that's expected
        assert forwards[0]["channel_id"] == ""
        assert forwards[0]["ts"] == ""

    def test_attachment_without_msg_markers_ignored(self):
        event = {
            "text": "see this",
            "attachments": [{"title": "some unrelated unfurl", "text": "web preview"}],
        }
        assert _extract_forwards(event) == []

    def test_attachment_with_channel_id_and_ts_counts_even_without_is_msg_unfurl(self):
        event = {
            "text": "",
            "attachments": [
                {
                    "channel_id": "C1",
                    "ts": "123.456",
                    "text": "body",
                }
            ],
        }
        forwards = _extract_forwards(event)
        assert len(forwards) == 1
        assert forwards[0]["channel_id"] == "C1"

    def test_empty_event(self):
        assert _extract_forwards({}) == []

    def test_empty_body_attachment_skipped(self):
        event = {
            "attachments": [
                {
                    "is_msg_unfurl": True,
                    "channel_id": "C1",
                    "ts": "1.2",
                    "text": "",
                }
            ],
        }
        assert _extract_forwards(event) == []

    def test_multiple_forwards(self):
        event = {
            "attachments": [
                {
                    "is_msg_unfurl": True,
                    "channel_id": "C1",
                    "ts": "1.1",
                    "text": "first",
                },
                {
                    "is_msg_unfurl": True,
                    "channel_id": "C2",
                    "ts": "2.2",
                    "text": "second",
                },
            ],
        }
        forwards = _extract_forwards(event)
        assert len(forwards) == 2
        assert forwards[0]["text"] == "first"
        assert forwards[1]["text"] == "second"


# ---------------------------------------------------------------------------
# _render_forward
# ---------------------------------------------------------------------------


class TestRenderForward:
    def test_chopin_rendering_contains_required_fields(self):
        fwd = _extract_forwards(CHOPIN_EVENT)[0]
        rendered = _render_forward(fwd)
        # The three things the Apr 17 failure proved we needed
        assert "C08M9HWQWV8" in rendered
        assert "1776404384.245429" in rendered
        assert "AGFUS" in rendered
        # Structural markers
        assert rendered.startswith("<forwarded_message>")
        assert rendered.endswith("</forwarded_message>")
        assert "<channel_id>C08M9HWQWV8</channel_id>" in rendered
        assert "<thread_ts>1776404384.245429</thread_ts>" in rendered

    def test_source_line_formatted(self):
        fwd = {
            "channel_name": "soln-quickbooks",
            "author_name": "Linda C",
            "ts": "1776404384.245429",
            "channel_id": "C08M9HWQWV8",
            "text": "body",
        }
        rendered = _render_forward(fwd)
        assert (
            "<source>#soln-quickbooks · @Linda C · 1776404384.245429</source>"
            in rendered
        )

    def test_missing_channel_id_omits_tag(self):
        fwd = {"text": "body"}
        rendered = _render_forward(fwd)
        assert "<channel_id>" not in rendered
        assert "<thread_ts>" not in rendered
        assert "<source>" not in rendered
        assert "body" in rendered

    def test_empty_body_still_renders_tags(self):
        fwd = {"channel_id": "C1", "ts": "1.0", "text": ""}
        rendered = _render_forward(fwd)
        assert "<body>" in rendered
        assert "</body>" in rendered


# ---------------------------------------------------------------------------
# _ingest_event integration
# ---------------------------------------------------------------------------


def _make_frontend(
    allowed_user_ids: set[str] | None = None,
    allowed_bot_ids: set[str] | None = None,
    silent_sender_ids: set[str] | None = None,
    blocked_senders: set[str] | None = None,
    bot_policies: dict[str, object] | None = None,
) -> SlackFrontend:
    with patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls:
        mock_app = MagicMock()
        mock_app.client = MagicMock()
        mock_app_cls.return_value = mock_app
        fe = SlackFrontend(
            app_token="xapp-fake",
            token="xoxp-fake",
            user_id="UBOT",
            allowed_user_ids=allowed_user_ids or {"*"},
            allowed_bot_ids=allowed_bot_ids,
            silent_sender_ids=silent_sender_ids,
            blocked_senders=blocked_senders,
            bot_policies=bot_policies,
        )
    fe._on_message = AsyncMock()
    # short-circuit helpers that would hit the network
    fe._resolve_sender = AsyncMock(return_value="chopin")  # type: ignore[assignment]
    fe._resolve_session_metadata = AsyncMock()  # type: ignore[assignment]
    return fe


def _install_replies_mock(fe: SlackFrontend, **kwargs) -> AsyncMock:
    """Attach an AsyncMock to fe._app.client.conversations_replies and return it.

    Returning the mock directly avoids the static type checker losing track
    of the attribute as it's overwritten on a slack_sdk client.
    """
    mock = AsyncMock(**kwargs)
    fe._app.client.conversations_replies = mock  # type: ignore[invalid-assignment]
    return mock


class TestIngestEventForwards:
    async def test_chopin_repro_includes_forward_in_prompt(self):
        fe = _make_frontend()
        await fe._ingest_event(dict(CHOPIN_EVENT))

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, text = fe._on_message.call_args[0]  # type: ignore[union-attr]

        assert "C08M9HWQWV8" in text
        assert "1776404384.245429" in text
        assert "AGFUS" in text
        assert '[from-id: U03DXM5L8KX] [display: "chopin"] Help…' in text
        # forwarded block comes before the cover note
        assert text.index("<forwarded_message>") < text.index("Help…")
        source = fe._on_message.call_args.kwargs["source_event"]
        assert source.user == "U03DXM5L8KX"
        assert source.bot_id == ""
        assert source.ts == CHOPIN_EVENT["ts"]
        assert source.payload(replayed=False)["is_original_event"] is False

    async def test_bare_forward_without_cover_text(self):
        fe = _make_frontend()
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700001.000000",
            "attachments": [
                {
                    "is_msg_unfurl": True,
                    "channel_id": "C1",
                    "ts": "100.200",
                    "author_name": "Alice",
                    "text": "question body",
                }
            ],
        }
        await fe._ingest_event(event)

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, text = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "question body" in text
        assert '[from-id: U03DXM5L8KX] [display: "chopin"]' in text

    async def test_forward_plus_files(self):
        fe = _make_frontend()
        fe._save_files = AsyncMock(return_value=["[File saved: doc.pdf]"])  # type: ignore[assignment]

        event = {
            "type": "message",
            "subtype": "file_share",
            "user": "U03DXM5L8KX",
            "text": "please review",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700002.000000",
            "files": [{"id": "F1", "name": "doc.pdf"}],
            "attachments": [
                {
                    "is_msg_unfurl": True,
                    "channel_id": "C2",
                    "ts": "200.300",
                    "text": "linked thread body",
                }
            ],
        }
        await fe._ingest_event(event)

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, text = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "linked thread body" in text
        assert "[File saved: doc.pdf]" in text
        assert "please review" in text

    async def test_no_forward_no_text_no_files_skipped(self):
        fe = _make_frontend()
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700003.000000",
        }
        await fe._ingest_event(event)
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    async def test_existing_plain_text_still_works(self):
        fe = _make_frontend()
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "just a normal DM",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700004.000000",
        }
        await fe._ingest_event(event)

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, text = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert text == '[from-id: U03DXM5L8KX] [display: "chopin"] just a normal DM'

    async def test_app_post_blocks_reach_prompt(self):
        fe = _make_frontend()
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "GitHub",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700010.000000",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": "PR #99"}},
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "merged by bob"},
                },
            ],
        }
        await fe._ingest_event(event)

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, payload = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "PR #99" in payload
        assert "merged by bob" in payload

    async def test_non_forward_attachment_reaches_prompt(self):
        fe = _make_frontend()
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "check this out",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700011.000000",
            "attachments": [
                {"title": "Article title", "text": "Article preview body"},
            ],
        }
        await fe._ingest_event(event)

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, payload = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "check this out" in payload
        assert "Article title" in payload
        assert "Article preview body" in payload

    async def test_app_only_blocks_no_text_still_processed(self):
        # event.text is empty but blocks carry content; should not be skipped.
        fe = _make_frontend()
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700012.000000",
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "lone block"}},
            ],
        }
        await fe._ingest_event(event)
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, payload = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "lone block" in payload

    async def test_rich_text_quote_from_blocks(self):
        fe = _make_frontend()
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "thoughts?",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700005.000000",
            "blocks": [
                {
                    "type": "rich_text",
                    "elements": [
                        {
                            "type": "rich_text_quote",
                            "elements": [
                                {"type": "text", "text": "quoted content here"},
                            ],
                        }
                    ],
                }
            ],
        }
        await fe._ingest_event(event)

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, text = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "quoted content here" in text
        assert "thoughts?" in text


# ---------------------------------------------------------------------------
# Thread-context fetch (mid-thread mention)
# ---------------------------------------------------------------------------


def _mid_thread_event(
    text: str = "<@UBOT> help", ts: str = "1776800010.000000"
) -> dict:
    return {
        "type": "message",
        "user": "U03DXM5L8KX",
        "text": text,
        "channel": "C9999",
        "channel_type": "channel",
        "ts": ts,
        "thread_ts": "1776800001.000000",
    }


class TestThreadContextFetch:
    async def test_mid_thread_mention_fetches_and_includes_context(self):
        fe = _make_frontend()
        replies = _install_replies_mock(
            fe,
            return_value={
                "messages": [
                    {
                        "ts": "1776800001.000000",
                        "user": "U_ALICE",
                        "text": "starting point",
                    },
                    {
                        "ts": "1776800002.000000",
                        "user": "U_BOB",
                        "text": "follow up",
                    },
                    {
                        "ts": "1776800010.000000",
                        "user": "U03DXM5L8KX",
                        "text": "<@UBOT> help",
                    },
                ]
            },
        )
        await fe._ingest_event(_mid_thread_event())

        replies.assert_awaited_once()
        kwargs = replies.call_args.kwargs
        assert kwargs["channel"] == "C9999"
        assert kwargs["ts"] == "1776800001.000000"

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, payload = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "<thread_context>" in payload
        assert "starting point" in payload
        assert "follow up" in payload
        # current message must NOT appear inside the context block.
        ctx_block = payload.split("</thread_context>")[0]
        assert "1776800010.000000" not in ctx_block
        # context block precedes the immutable sender marker.
        assert payload.index("<thread_context>") < payload.index("[from-id:")

    async def test_top_level_message_does_not_fetch(self):
        fe = _make_frontend()
        replies = _install_replies_mock(fe)
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "<@UBOT> hi",
            "channel": "C9999",
            "channel_type": "channel",
            "ts": "1776800020.000000",
            # no thread_ts → top-level message
        }
        await fe._ingest_event(event)
        replies.assert_not_called()

    async def test_thread_root_message_does_not_fetch(self):
        # thread_ts == ts means this IS the thread root, not a reply into one.
        fe = _make_frontend()
        replies = _install_replies_mock(fe)
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "<@UBOT> kick off",
            "channel": "C9999",
            "channel_type": "channel",
            "ts": "1776800030.000000",
            "thread_ts": "1776800030.000000",
        }
        await fe._ingest_event(event)
        replies.assert_not_called()

    async def test_second_message_in_session_skips_refetch(self):
        fe = _make_frontend()
        replies = _install_replies_mock(
            fe,
            return_value={
                "messages": [
                    {
                        "ts": "1776800001.000000",
                        "user": "U_ALICE",
                        "text": "earlier",
                    },
                ]
            },
        )
        await fe._ingest_event(_mid_thread_event(ts="1776800010.000000"))
        await fe._ingest_event(_mid_thread_event(ts="1776800011.000000"))
        # Only the first ingest in this session should trigger the fetch.
        assert replies.await_count == 1

    async def test_api_failure_does_not_block_message(self):
        fe = _make_frontend()
        _install_replies_mock(fe, side_effect=RuntimeError("slack api down"))
        await fe._ingest_event(_mid_thread_event())
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, payload = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "<thread_context>" not in payload
        assert '[from-id: U03DXM5L8KX] [display: "chopin"]' in payload

    async def test_empty_thread_response_no_context_block(self):
        fe = _make_frontend()
        _install_replies_mock(
            fe,
            return_value={
                "messages": [
                    # only the current message comes back; nothing prior.
                    {
                        "ts": "1776800010.000000",
                        "user": "U03DXM5L8KX",
                        "text": "<@UBOT> help",
                    },
                ]
            },
        )
        await fe._ingest_event(_mid_thread_event())
        _, payload = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "<thread_context>" not in payload

    async def test_app_bot_message_uses_username(self):
        fe = _make_frontend()
        _install_replies_mock(
            fe,
            return_value={
                "messages": [
                    {
                        "ts": "1776800001.000000",
                        "bot_id": "B1",
                        "username": "github-bot",
                        "text": "PR opened",
                    },
                ]
            },
        )
        await fe._ingest_event(_mid_thread_event())
        _, payload = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert 'author="github-bot"' in payload
        assert "PR opened" in payload


# ---------------------------------------------------------------------------
# _ingest_event trusted-bot handling (HubSpot / Jira app posts)
# ---------------------------------------------------------------------------


def _bot_event(bot_id: str = "B07JPABE2", **overrides) -> dict:
    """A real-shaped bot_message: no user field, empty text, content in attachments."""
    event = {
        "type": "message",
        "subtype": "bot_message",
        "text": "",
        "bot_id": bot_id,
        "channel": "C07EBTHK6",
        "channel_type": "channel",
        "ts": "1781239423.701139",
        "attachments": [
            {
                "id": 1,
                "fallback": "HubSpot deal moved to Closed Won",
                "pretext": "HubSpot deal moved to Closed Won",
                "title": "Acme Corp",
            }
        ],
    }
    event.update(overrides)
    return event


def _rules(*pairs: tuple[str, str]) -> tuple[_BotRule, ...]:
    return tuple(
        _BotRule(name, re.compile(expr, re.IGNORECASE)) for name, expr in pairs
    )


def _policy(
    mode: str,
    *,
    mentions_agent: bool = False,
    process_if: tuple[_BotRule, ...] = (),
    drop_before_ai: tuple[_BotRule, ...] = (),
    audit_dropped_events: bool = True,
) -> _BotPolicy:
    return _BotPolicy(
        mode, mentions_agent, process_if, drop_before_ai, audit_dropped_events
    )


class TestBotPolicy:
    def test_absent_policy_means_normal_trusted_bot_behavior(self):
        assert _parse_bot_policy("B1", None) is None

    def test_defaults_to_all_with_empty_lists(self):
        assert _parse_bot_policy("B1", {}) == _policy("all")

    def test_audit_defaults_to_true(self):
        """A gate that discards work before the agent sees it must be audible.

        With it off, the first symptom of a pattern that does not match what its
        author expected is silence.
        """
        assert _parse_bot_policy("B1", {}).audit_dropped_events is True

    @pytest.mark.parametrize(
        ("raw", "message"),
        [
            ("drop", "expected a mapping"),
            ({"mode": "typo"}, "unknown mode"),
            ({"mode": "mention_or_high_value_only"}, "unknown mode"),
            ({"process_if": "x"}, "must be a list"),
            ({"process_if": [1]}, "must be a mapping"),
            ({"drop_before_ai": "x"}, "must be a list"),
            ({"process_if": ["unknown"]}, "must be a"),
            ({"drop_before_ai": ["explicitly_mentions_agent"]}, "must be a"),
            ({"process_if": [{"match": "x"}]}, "non-empty"),
            ({"process_if": [{"name": "x"}]}, "non-empty"),
            ({"process_if": [{"name": "x", "match": "  "}]}, "non-empty"),
            ({"process_if": [{"name": "x", "match": "a("}]}, "invalid regular"),
            ({"audit_dropped_events": "yes"}, "must be true or false"),
        ],
    )
    def test_invalid_policy_drops_visibly(self, raw, message, caplog):
        """Fail-closed: a present-but-invalid policy drops, never widens back
        into the unrestricted trusted-bot bypass."""
        with caplog.at_level("ERROR", logger="claude_on_the_fly.slack"):
            policy = _parse_bot_policy("B1", raw)
        assert policy is not None
        assert _bot_policy_decision(policy, text="anything", user_id="U1") == (
            False,
            "invalid_policy",
        )
        assert message in caplog.text

    def test_operator_patterns_are_compiled_in_order(self):
        policy = _parse_bot_policy(
            "B1",
            {
                "mode": "selective",
                "process_if": [
                    " explicitly_mentions_agent ",
                    {"name": " urgent ", "match": "P[12]"},
                    {"name": "ticket", "match": "new comment"},
                ],
                "drop_before_ai": [{"name": "routine", "match": "discovery booked"}],
                "audit_dropped_events": False,
            },
        )
        assert policy.mode == "selective"
        assert policy.mentions_agent is True
        assert [r.name for r in policy.process_if] == ["urgent", "ticket"]
        assert [r.name for r in policy.drop_before_ai] == ["routine"]
        assert policy.audit_dropped_events is False

    def test_patterns_are_case_insensitive_but_not_dotall(self):
        """`.` must not cross newlines.

        A Slack message flattened from blocks and attachments puts unrelated
        words a few characters apart across lines. With DOTALL the packaged
        support-escalation example matched a routine deal update.
        """
        policy = _parse_bot_policy(
            "B1",
            {
                "mode": "selective",
                "process_if": [{"name": "esc", "match": "support.{0,80}escalation"}],
            },
        )
        rule = policy.process_if[0]
        assert rule.pattern.search("SUPPORT needs escalation")
        assert not rule.pattern.search("Need support\n\nno escalation planned")

    def test_an_operator_can_opt_into_dotall(self):
        policy = _parse_bot_policy(
            "B1",
            {
                "mode": "selective",
                "process_if": [
                    {"name": "esc", "match": "(?s)support.{0,80}escalation"}
                ],
            },
        )
        assert policy.process_if[0].pattern.search("support\n\nescalation")

    @pytest.mark.parametrize(
        ("policy", "text", "expected"),
        [
            (_policy("all"), "anything", (True, "mode_all")),
            (_policy("drop"), "<@U1>", (False, "mode_drop")),
            (
                _policy("selective", mentions_agent=True),
                "hello <@U1>",
                (True, "explicit_mention"),
            ),
            (_policy("selective", mentions_agent=True), "hello", (False, "unmatched")),
            (_policy("selective"), "anything", (False, "unmatched")),
            (
                _policy("selective", process_if=_rules(("ticket", "new comment"))),
                "A NEW COMMENT arrived",
                (True, "ticket"),
            ),
            (
                _policy(
                    "selective", drop_before_ai=_rules(("payment", "payment received"))
                ),
                "Payment received",
                (False, "payment"),
            ),
            (
                _policy(
                    "selective",
                    process_if=_rules(("first", "deal"), ("second", "deal")),
                ),
                "deal won",
                (True, "first"),
            ),
        ],
    )
    def test_decision_order(self, policy, text, expected):
        assert _bot_policy_decision(policy, text=text, user_id="U1") == expected

    def test_a_mention_is_ignored_when_the_condition_is_not_listed(self):
        """The condition is read now. It used to be accepted and never consulted,
        so the mention check ran whether or not an operator asked for it."""
        policy = _policy("selective", mentions_agent=False)
        assert _bot_policy_decision(policy, text="hi <@U1>", user_id="U1") == (
            False,
            "unmatched",
        )


class TestIngestEventTrustedBot:
    @pytest.mark.parametrize("delivery", ["history", "failed_event"])
    async def test_recovered_bot_event_never_claims_fresh_provenance(self, delivery):
        fe = _make_frontend(allowed_bot_ids={"B07JPABE2"})
        event = _bot_event(
            text="<@UBOT> /gf-automation:run example-minutes 2026-10-30",
            attachments=[],
            ts=f"{time.time():.6f}",
        )
        if delivery == "history":
            await fe._ingest_missed(event["channel"], "", [event])
        else:
            fe._failed_events.record_failure(event)
            await fe._replay_failed_events()
        fe._on_message.assert_awaited_once()
        source = fe._on_message.call_args.kwargs["source_event"]
        assert source.text == event["text"]
        assert source.payload(replayed=False)["is_replayed"] is True
        assert source.payload(replayed=False)["is_original_event"] is False

    async def test_workflow_event_reaches_the_agent_prompt(self, tmp_path, monkeypatch):
        from claude_on_the_fly import agent
        from claude_on_the_fly import orchestrator as orch_mod

        monkeypatch.setattr(orch_mod, "DATA_DIR", tmp_path)
        fe = _make_frontend(allowed_bot_ids={"B07JPABE2"})
        fe.notify_start = AsyncMock()
        fe.notify_complete = AsyncMock()
        fe.send_typing = AsyncMock()
        fe.send = AsyncMock(return_value=[])
        orch = orch_mod.Orchestrator(fe, "slack")
        fe._on_message = orch.on_message
        original = "<@UBOT> /gf-automation:run example-minutes 2026-10-30"
        event = _bot_event(text=original, attachments=[])
        run = AsyncMock(return_value=Response(body="prepared"))
        with patch.object(agent, "run", run):
            await fe._ingest_event(event)
            await asyncio.gather(*orch._running.values())
        metadata = json.loads(run.call_args.args[2].splitlines()[-2])
        assert metadata["ts"] == event["ts"]
        assert metadata["thread_ts"] == event["ts"]
        assert metadata["text"] == original
        assert metadata["bot_id"] == event["bot_id"]
        assert metadata["is_original_event"] is True

    async def test_workflow_handoff_retains_original_message_identity_and_text(self):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies={
                "B07JPABE2": {
                    "mode": "selective",
                    "process_if": ["explicitly_mentions_agent"],
                }
            },
        )
        original = "<@UBOT> /gf-automation:run example-minutes 2026-10-30"
        event = _bot_event(
            text=original,
            thread_ts="1781239400.000001",
            user="UBOTUSER",
            app_id="A1",
            bot_profile={"app_id": "A_CONFLICT", "user_id": "U_CONFLICT"},
            attachments=[],
        )
        await fe._ingest_event(event)

        _, text = fe._on_message.call_args.args
        assert "<@UBOT>" not in text  # Routing still strips the mention.
        source = fe._on_message.call_args.kwargs["source_event"]
        event["text"] = "later edit"
        event["bot_profile"]["app_id"] = "later profile"
        payload = source.payload(replayed=False)
        assert payload["text"] == original
        assert payload["ts"] == "1781239423.701139"
        assert payload["thread_ts"] == "1781239400.000001"
        assert payload["channel_id"] == "C07EBTHK6"
        assert payload["bot_id"] == "B07JPABE2"
        assert payload["user"] == "UBOTUSER"
        assert payload["app_id"] == "A1"
        assert payload["bot_profile"] == {
            "app_id": "A_CONFLICT",
            "user_id": "U_CONFLICT",
        }
        assert payload["is_original_event"] is True

    @staticmethod
    def _selective_policy(**overrides) -> dict[str, object]:
        policy: dict[str, object] = {
            "mode": "selective",
            "process_if": [
                "explicitly_mentions_agent",
                {
                    "name": "ticket_comment_or_mention",
                    "match": "new (ticket )?(comment|reply|mention)",
                },
                {"name": "support_escalation", "match": "support escalation"},
            ],
            "drop_before_ai": [
                {"name": "discovery_booked", "match": "discovery booked"},
                {"name": "payment_notification", "match": "payment received"},
            ],
            "audit_dropped_events": True,
        }
        policy.update(overrides)
        return {"B07JPABE2": policy}

    async def test_trusted_bot_dispatches_with_attachment_content(self):
        fe = _make_frontend(allowed_bot_ids={"B07JPABE2"})
        await fe._ingest_event(_bot_event())

        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        _, text = fe._on_message.call_args[0]  # type: ignore[union-attr]
        assert "HubSpot deal moved to Closed Won" in text

    async def test_untrusted_bot_is_skipped(self):
        fe = _make_frontend(allowed_bot_ids={"B07JPABE2"})
        await fe._ingest_event(_bot_event(bot_id="B_OTHER"))
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    @staticmethod
    def _personal_app_post(**overrides) -> dict:
        # A person's own app (slacker.sh, a Slack workflow client) posting
        # with their user token: Slack stamps the person's `user` beside the
        # app's bot_id and bot_profile, and sets no subtype.
        event = {
            "type": "message",
            "text": "<@UBOT> what changed in ACE-1?",
            "user": "U_PERSON",
            "bot_id": "B_PERSONAL_APP",
            "app_id": "A_PERSONAL_APP",
            "bot_profile": {"id": "B_PERSONAL_APP", "app_id": "A_PERSONAL_APP"},
            "channel": "C07EBTHK6",
            "channel_type": "channel",
            "ts": "1781239500.000100",
        }
        event.update(overrides)
        return event

    @staticmethod
    def _users_info(fe: SlackFrontend, **user) -> AsyncMock:
        mock = AsyncMock(return_value={"user": {"id": "U_PERSON", **user}})
        fe._app.client.users_info = mock  # type: ignore[invalid-assignment]
        return mock

    async def test_a_person_posting_through_their_own_app_is_that_person(self):
        fe = _make_frontend()
        lookup = self._users_info(fe, is_bot=False, deleted=False)
        await fe._ingest_event(self._personal_app_post())
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
        lookup.assert_awaited_once_with(user="U_PERSON")
        # The second post reuses the answer instead of asking Slack again.
        await fe._ingest_event(self._personal_app_post(ts="1781239500.000200"))
        assert lookup.await_count == 1

    async def test_a_personal_app_post_still_meets_the_person_allowlist(self):
        fe = _make_frontend(allowed_user_ids={"U_SOMEONE_ELSE"})
        self._users_info(fe, is_bot=False, deleted=False)
        await fe._ingest_event(self._personal_app_post())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    async def test_a_blocked_person_stays_blocked_through_an_app(self):
        fe = _make_frontend(blocked_senders={"U_PERSON"})
        self._users_info(fe, is_bot=False, deleted=False)
        await fe._ingest_event(self._personal_app_post())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    @pytest.mark.parametrize(
        "user",
        [{"is_bot": True, "deleted": False}, {"is_bot": False, "deleted": True}],
        ids=["bot-user", "deactivated"],
    )
    async def test_an_app_post_whose_user_is_not_a_live_person_stays_a_bot(self, user):
        # A bot-token app stamps its own bot user as `user`: that is the
        # post d88edd8 stopped `*` from admitting, and it stays stopped.
        fe = _make_frontend()
        self._users_info(fe, **user)
        await fe._ingest_event(self._personal_app_post())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    async def test_a_failed_person_lookup_drops_the_post_loudly(self, caplog):
        fe = _make_frontend()
        fe._app.client.users_info = AsyncMock(side_effect=RuntimeError("ratelimited"))  # type: ignore[invalid-assignment]
        with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
            await fe._ingest_event(self._personal_app_post())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "U_PERSON" in caplog.text and "ratelimited" in caplog.text
        # A failure is remembered briefly (fail-closed), so an outage
        # does not turn every post into a fresh API call; the entry
        # carries an expiry, not a permanent verdict.
        cached, expiry = fe._human_user_cache["U_PERSON"]
        assert cached is False and expiry > 0
        await fe._ingest_event(self._personal_app_post(ts="1781239500.000300"))
        assert fe._app.client.users_info.await_count == 1  # type: ignore[union-attr]

    async def test_a_bot_message_subtype_is_a_bot_whatever_user_it_names(self):
        fe = _make_frontend()
        lookup = self._users_info(fe, is_bot=False, deleted=False)
        await fe._ingest_event(self._personal_app_post(subtype="bot_message"))
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        lookup.assert_not_awaited()

    async def test_our_own_user_through_another_app_is_not_a_person(self):
        # The agent's own scripts post with its user token through other
        # apps. Taking those as a person would make the agent answer itself.
        fe = _make_frontend()
        lookup = self._users_info(fe, is_bot=False, deleted=False)
        await fe._ingest_event(self._personal_app_post(user="UBOT"))
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        lookup.assert_not_awaited()

    async def test_a_listed_app_keeps_its_bot_policy(self):
        # An operator who listed the app chose the bot path and its policy.
        fe = _make_frontend(
            allowed_bot_ids={"B_PERSONAL_APP"},
            bot_policies={
                "B_PERSONAL_APP": {
                    "mode": "selective",
                    "drop_before_ai": [{"name": "ace", "match": "ACE-1"}],
                }
            },
        )
        lookup = self._users_info(fe, is_bot=False, deleted=False)
        await fe._ingest_event(self._personal_app_post())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        lookup.assert_not_awaited()

    async def test_an_untrusted_bot_that_mentions_us_is_dropped_at_info(self, caplog):
        # A bot that tags the agent addressed it on purpose. Its drop stays
        # a drop, but at INFO: a DEBUG-only drop is why Yujin's 12-20
        # question left no trace in the deployed log.
        fe = _make_frontend()
        self._users_info(fe, is_bot=True, deleted=False)
        with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
            await fe._ingest_event(self._personal_app_post())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "skipped: untrusted" in caplog.text
        assert "bot_id=B_PERSONAL_APP" in caplog.text

    async def test_an_untrusted_bot_that_does_not_mention_us_stays_at_debug(
        self, caplog
    ):
        # Routine bot traffic (88 posts a day on one install) stays out of
        # the INFO log.
        fe = _make_frontend()
        self._users_info(fe, is_bot=True, deleted=False)
        with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
            await fe._ingest_event(self._personal_app_post(text="deploy finished"))
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "skipped: untrusted" not in caplog.text

    async def test_bot_message_skipped_when_no_bots_allowlisted(self):
        fe = _make_frontend()  # default: no allowed_bot_ids
        await fe._ingest_event(_bot_event())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    async def test_blocked_bot_is_skipped_even_if_allowlisted(self):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"}, blocked_senders={"B07JPABE2"}
        )
        await fe._ingest_event(_bot_event())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    async def test_trusted_bot_in_channel_needs_no_mention(self):
        # Channel post with no @mention still goes through for a trusted bot.
        fe = _make_frontend(allowed_bot_ids={"B07JPABE2"})
        await fe._ingest_event(_bot_event())
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]

    async def test_trusted_bot_bypasses_restricted_user_allowlist(self):
        # sender_id is "" for a bot; a non-"*" user allowlist must not drop it.
        fe = _make_frontend(
            allowed_user_ids={"USOMEONE"}, allowed_bot_ids={"B07JPABE2"}
        )
        await fe._ingest_event(_bot_event())
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]

    async def test_selective_policy_drops_routine_event_before_agent(self, caplog):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies=self._selective_policy(),
        )
        event = _bot_event(
            text="*Discovery booked*\nInvitee: Customer",
            attachments=[],
        )

        with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
            await fe._ingest_event(event)

        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert f"{event['channel']}:{event['ts']}" in fe._processed_ts
        assert fe._sessions == {}
        assert fe._active_channels[event["channel"]] == event["ts"]
        assert fe._channel_types[event["channel"]] == event["channel_type"]
        audit_row = next(row for row in caplog.messages if "decision=drop" in row)
        assert "reason=discovery_booked" in audit_row
        assert "Invitee" not in audit_row
        assert "Customer" not in audit_row

    async def test_policy_checks_flattened_attachment_content(self):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies=self._selective_policy(),
        )
        await fe._ingest_event(_bot_event())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    async def test_selective_policy_direct_mention_always_processes(self):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies=self._selective_policy(),
        )
        await fe._ingest_event(
            _bot_event(text="<@UBOT> Discovery booked", attachments=[])
        )
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]

    async def test_an_accepted_mention_reaches_the_agent_without_the_token(self):
        """The human mention path strips it; this one did not.

        A bot accepted by `explicit_mention` handed the agent a prompt still
        carrying the raw routing token.
        """
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies=self._selective_policy(),
        )
        await fe._ingest_event(
            _bot_event(text="<@UBOT> please look at this", attachments=[])
        )
        (_channel, delivered), _kwargs = fe._on_message.await_args  # type: ignore[union-attr]
        assert "<@UBOT>" not in delivered
        assert "please look at this" in delivered

    async def test_selective_policy_processes_ticket_comment_without_mention(self):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies=self._selective_policy(),
        )
        await fe._ingest_event(
            _bot_event(text="New comment on ticket 12345", attachments=[])
        )
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]

    async def test_selective_policy_processes_support_escalation_without_mention(
        self,
    ):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies=self._selective_policy(),
        )
        await fe._ingest_event(
            _bot_event(text="Support escalation — Severity: S1", attachments=[])
        )
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]

    async def test_selective_policy_drops_unmatched_bot_event(self, caplog):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies=self._selective_policy(audit_dropped_events=False),
        )
        with caplog.at_level("DEBUG", logger="claude_on_the_fly.slack"):
            await fe._ingest_event(
                _bot_event(text="A new automation event", attachments=[])
            )
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "reason=unmatched" in caplog.text

    async def test_invalid_policy_drops_the_trusted_bot_event(self):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"},
            bot_policies={"B07JPABE2": {"mode": "typo"}},
        )
        await fe._ingest_event(_bot_event())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

    async def test_trusted_bot_sender_comes_from_username(self):
        fe = _make_frontend(allowed_bot_ids={"B07JPABE2"})
        await fe._ingest_event(_bot_event(username="HubSpot"))
        assert fe._sender_names[next(iter(fe._sender_names))] == "HubSpot"
        # never falls back to the human user lookup
        fe._resolve_sender.assert_not_awaited()  # type: ignore[union-attr]

    async def test_silenced_bot_reply_is_omitted(self):
        fe = _make_frontend(
            allowed_bot_ids={"B07JPABE2"}, silent_sender_ids={"B07JPABE2"}
        )
        fe._app.client.chat_postMessage = AsyncMock()  # type: ignore[invalid-assignment]
        event = _bot_event()

        await fe._ingest_event(event)
        session_id = _session_key(event["channel"], event["ts"])
        await fe.notify_start(session_id)
        delivered = await fe.send(session_id, Response(body="done"))

        assert delivered == []
        fe._app.client.chat_postMessage.assert_not_awaited()

    async def test_non_silenced_bot_reply_is_posted(self):
        fe = _make_frontend(allowed_bot_ids={"B07JPABE2"})
        fe._app.client.chat_postMessage = AsyncMock(  # type: ignore[invalid-assignment]
            return_value={"ok": True, "ts": "99.0"}
        )
        event = _bot_event()

        await fe._ingest_event(event)
        session_id = _session_key(event["channel"], event["ts"])
        await fe.notify_start(session_id)
        await fe.send(session_id, Response(body="done"))

        fe._app.client.chat_postMessage.assert_awaited_once()

    async def test_silenced_user_reply_is_omitted(self):
        fe = _make_frontend(silent_sender_ids={"U03DXM5L8KX"})
        fe._app.client.chat_postMessage = AsyncMock()  # type: ignore[invalid-assignment]
        event = {
            "type": "message",
            "user": "U03DXM5L8KX",
            "text": "hello",
            "channel": "D0AMMU8BJSY",
            "channel_type": "im",
            "ts": "1776700009.000000",
        }

        await fe._ingest_event(event)
        session_id = _session_key(event["channel"], event["ts"])
        await fe.notify_start(session_id)
        delivered = await fe.send(session_id, Response(body="done"))

        assert delivered == []
        fe._app.client.chat_postMessage.assert_not_awaited()
