"""A saved backlog replays only into the channel it was saved from.

Three paths replay stored events -- the gated backlog (`_replay_gated`), the
mention notice's button (`_on_replay_action`), and catch-up (`_ingest_missed`)
-- and each must refuse an event naming another channel: the press or scan
that released it authorized one channel only. An event with no channel field
is that channel's own and replays.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

from claude_on_the_fly.slack import _session_key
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


def _tap() -> dict:
    return {
        "user": {"id": "U_ALLOWED", "name": "hoss"},
        "channel": {"id": "C1"},
        "response_url": "https://hooks.slack.com/actions/2",
        "actions": [{"action_id": "replay", "value": "C1|t1"}],
    }


def _hold(frontend, *events: dict) -> None:
    frontend._untagged_msgs[(_session_key("C1", "t1"), "U_ALLOWED")] = list(events)
    frontend._delete_ephemeral = AsyncMock()
    frontend._ingest_event = AsyncMock()


def _untagged(ts: str, channel: str | None) -> dict:
    event = {"ts": ts, "thread_ts": "t1", "text": "mine", "user": "U_ALLOWED"}
    if channel is not None:
        event["channel"] = channel
    return event


async def test_replay_action_drops_a_foreign_event_and_runs_its_own(frontend, caplog):
    _hold(frontend, _untagged("90.0", "C2"), _untagged("90.1", "C1"))
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await frontend._on_replay_action(_tap())
    [call] = frontend._ingest_event.await_args_list
    assert call.args[0]["channel"] == "C1"
    assert "saved event channel changed" in caplog.text
    # The card is still taken back: the press was honoured for its own backlog.
    frontend._delete_ephemeral.assert_awaited_once_with(
        "https://hooks.slack.com/actions/2"
    )


async def test_replay_action_foreign_event_does_not_reset_the_budget(frontend):
    session_id = _session_key("C1", "t1")
    frontend._reply_counts[session_id] = 7
    _hold(frontend, _untagged("90.0", "C2"))
    await frontend._on_replay_action(_tap())
    frontend._ingest_event.assert_not_awaited()
    assert frontend._reply_counts[session_id] == 7
    frontend._delete_ephemeral.assert_awaited_once()


async def test_replay_action_event_with_no_channel_replays(frontend):
    _hold(frontend, _untagged("90.0", None))
    await frontend._on_replay_action(_tap())
    frontend._ingest_event.assert_awaited_once()


async def test_ingest_missed_drops_a_foreign_message_but_advances(frontend, caplog):
    frontend._ingest_event = AsyncMock()
    frontend._advance_position = MagicMock()
    now = time.time()
    foreign = {"ts": f"{now:.6f}", "channel": "C2", "text": "theirs", "user": "U1"}
    own = {"ts": f"{now + 1:.6f}", "channel": "C1", "text": "mine", "user": "U1"}
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await frontend._ingest_missed("C1", "", [foreign, own])
    [call] = frontend._ingest_event.await_args_list
    assert call.args[0] is own
    assert "saved event channel changed" in caplog.text
    # The position moves past the foreign message too, or every later scan
    # would re-read and re-drop it.
    advanced = [call.args[2] for call in frontend._advance_position.call_args_list]
    assert advanced == [foreign["ts"], own["ts"]]


async def test_ingest_missed_message_with_no_channel_is_filled_and_run(frontend):
    frontend._ingest_event = AsyncMock()
    frontend._advance_position = MagicMock()
    msg = {"ts": f"{time.time():.6f}", "text": "mine", "user": "U1"}
    await frontend._ingest_missed("C1", "", [msg])
    assert msg["channel"] == "C1"
    frontend._ingest_event.assert_awaited_once()
