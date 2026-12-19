"""Gap tests for orchestrator: queue caps, error text, token rotation, identity."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from claude_on_the_fly import orchestrator as orchestrator_mod
from claude_on_the_fly import sandbox
from claude_on_the_fly.agent import Response
from claude_on_the_fly.events import EventLog
from claude_on_the_fly.orchestrator import Orchestrator, Turn
from tests import test_orchestrator as _orchestrator_tests
from tests.test_orchestrator import StubFrontend, _profile

# Fixtures reused from the orchestrator suite. `journal_in_tmp` is autouse there:
# without it every Orchestrator here would share one pending-turn journal.
frontend = _orchestrator_tests.frontend
journal_in_tmp = _orchestrator_tests.journal_in_tmp


def make_orchestrator(frontend: StubFrontend, tmp_path: Path) -> Orchestrator:
    return Orchestrator(frontend, "test", event_log=EventLog(tmp_path / "events.jsonl"))


def full_queue(count: int = orchestrator_mod.MAX_QUEUED_TURNS) -> asyncio.Queue:
    queue: asyncio.Queue = asyncio.Queue(maxsize=orchestrator_mod.MAX_QUEUED_TURNS)
    for index in range(count):
        queue.put_nowait(Turn(f"queued {index}"))
    return queue


def test_public_error_caps_the_detail_at_five_hundred_characters():
    message = orchestrator_mod._public_error("Agent failed", "x" * 900)
    prefix, _, detail = message.partition(": ")
    assert prefix == "Agent failed"
    assert detail == "x" * 500 + "…"


def test_public_error_with_no_detail_is_just_the_prefix():
    assert orchestrator_mod._public_error("Agent failed", "  ") == "Agent failed"


# --- SessionPermissions.begin_turn ---


async def test_begin_turn_rotates_the_token_of_the_matching_session(frontend):
    permissions = orchestrator_mod.SessionPermissions(frontend, "test")
    service = MagicMock()
    permissions._services[1] = ("session-a", service)
    permissions.begin_turn(1, "session-a")
    service.rotate_token.assert_called_once_with()


async def test_begin_turn_leaves_another_session_alone(frontend):
    permissions = orchestrator_mod.SessionPermissions(frontend, "test")
    service = MagicMock()
    permissions._services[1] = ("session-a", service)
    permissions.begin_turn(1, "session-b")
    permissions.begin_turn(2, "session-a")
    service.rotate_token.assert_not_called()


# --- _enqueue at the cap ---


async def test_a_compaction_is_dropped_when_the_queue_is_full(frontend, tmp_path):
    orch = make_orchestrator(frontend, tmp_path)
    orch._queues[1] = full_queue()
    queued = await orch._enqueue(1, Turn("", compact=True, background=True))
    assert queued is False
    assert orch._queues[1].qsize() == orchestrator_mod.MAX_QUEUED_TURNS
    assert 1 not in orch._queued_compacts
    assert frontend.sent == []  # dropped quietly: the on-return gate re-queues it
    assert 1 not in orch._running


async def test_a_refused_turn_still_returns_false_when_the_notice_cannot_be_sent(
    frontend, tmp_path, caplog
):
    orch = make_orchestrator(frontend, tmp_path)
    orch._queues[1] = full_queue()
    frontend.send = AsyncMock(side_effect=RuntimeError("slack is down"))
    with caplog.at_level(logging.ERROR, logger=orchestrator_mod.logger.name):
        queued = await orch._enqueue(1, Turn("one more"))
    assert queued is False
    assert orch._queues[1].qsize() == orchestrator_mod.MAX_QUEUED_TURNS
    assert "could not tell chat_id=1 its turn was refused" in caplog.text


async def test_a_replayed_turn_waits_for_room_with_a_drain_running(frontend, tmp_path):
    orch = make_orchestrator(frontend, tmp_path)
    queue = full_queue()
    orch._queues[1] = queue
    release = asyncio.Event()
    consumed: list[Turn] = []

    async def drain(chat_id: int) -> None:
        consumed.append(await queue.get())
        await release.wait()

    with patch.object(orch, "_drain", drain):
        queued = await orch._enqueue(1, Turn("replay me", replayed=True))
    try:
        assert queued is True
        assert len(consumed) == 1  # the drain made room, so the put completed
        assert queue.qsize() == orchestrator_mod.MAX_QUEUED_TURNS
        assert orch.is_busy(1)
        assert frontend.sent == []  # a replay is never refused with a notice
    finally:
        release.set()
        await orch._running[1]


# --- sender identity ---


async def test_a_failing_sender_identity_does_not_stop_the_turn(
    frontend, tmp_path, caplog
):
    orch = make_orchestrator(frontend, tmp_path)
    # Fails for the memory-grant lookup only. The agent call asks again for the
    # display name and is not guarded, so a second failure would end the turn.
    frontend.sender_identity = MagicMock(
        side_effect=[RuntimeError("no identity"), "U1"]
    )
    named: list[str | None] = []
    real = sandbox.session_sender

    def spy(sender):
        named.append(sender)
        return real(sender)

    with (
        patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
        patch("claude_on_the_fly.orchestrator.agent") as mock_agent,
        patch.object(orch, "current_profile", return_value=_profile("codex")),
        patch.object(sandbox, "session_sender", spy),
        caplog.at_level(logging.ERROR, logger=orchestrator_mod.logger.name),
    ):
        mock_agent.run = AsyncMock(return_value=Response(body="answer"))
        mock_agent.ATTACHMENT_PLATFORMS = ()
        await orch._process(1, Turn("hi"))

    assert [r.body for _chat, r in frontend.sent] == ["answer"]
    assert mock_agent.run.call_args.kwargs["user_name"] == "U1"
    assert "sender_identity failed for chat 1" in caplog.text
    # With no identity the memory grant is named for nobody, never a stale sender.
    assert named == [None]
