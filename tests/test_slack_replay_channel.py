"""A gated backlog replays only into the channel it was gated in."""

from __future__ import annotations

from unittest.mock import AsyncMock

from tests.test_slack import frontend as slack_frontend

frontend = slack_frontend


async def test_an_event_saved_from_another_channel_is_dropped(frontend, caplog):
    frontend._ingest_event = AsyncMock()
    event = {"ts": "90.0", "channel": "C2", "bot_id": "B1", "text": "alert"}
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await frontend._replay_gated("C1", [event])
    frontend._ingest_event.assert_not_awaited()
    assert "saved event channel changed" in caplog.text


async def test_an_event_with_no_channel_replays_into_the_gated_channel(frontend):
    frontend._ingest_event = AsyncMock()
    event = {"ts": "90.0", "bot_id": "B1", "text": "alert"}
    await frontend._replay_gated("C1", [event])
    frontend._ingest_event.assert_awaited_once()


async def test_an_event_from_the_gated_channel_replays(frontend):
    frontend._ingest_event = AsyncMock()
    event = {"ts": "90.0", "channel": "C1", "bot_id": "B1", "text": "alert"}
    await frontend._replay_gated("C1", [event])
    frontend._ingest_event.assert_awaited_once()
