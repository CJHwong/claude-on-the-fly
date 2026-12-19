"""Intake and recovery hooks at their orchestrator call sites."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from claude_on_the_fly import orchestrator as orchestrator_mod
from claude_on_the_fly.agent import Response
from claude_on_the_fly.events import EventLog
from claude_on_the_fly.extensions import Hooks
from claude_on_the_fly.orchestrator import Orchestrator
from claude_on_the_fly.turns import PendingTurn
from tests.test_orchestrator import RoutingFrontend, _settle


@pytest.fixture(autouse=True)
def journal_in_tmp(tmp_path, monkeypatch):
    """Each test's pending-turn journal to itself, as in test_orchestrator."""
    monkeypatch.setattr(orchestrator_mod, "DATA_DIR", tmp_path)


@pytest.fixture
def event_log(tmp_path) -> EventLog:
    return EventLog(tmp_path / "events.jsonl")


class Intake:
    def __init__(self, *, claim=False, dispatch=None, cancel=(), failure=None):
        self._claim, self._dispatch, self._cancel = claim, dispatch, list(cancel)
        self._failure = failure
        self.dispatched: list[tuple[int, str, dict]] = []
        self.failures: list[tuple[str, str]] = []

    def claim(self, chat_id, text, route):
        if isinstance(self._claim, Exception):
            raise self._claim
        return self._claim

    async def dispatch(self, chat_id, turn, route):
        self.dispatched.append((chat_id, turn.text, route))
        if isinstance(self._dispatch, Exception):
            raise self._dispatch
        return self._dispatch

    def cancel(self, chat_id):
        return self._cancel

    async def on_failure(self, entry, exc, park):
        if self._failure is None:
            return False
        self.failures.append((entry.turn_id, self._failure))
        if self._failure == "park":
            park()
        return True


def _orch(event_log, *, intake=None, recovery=None) -> Orchestrator:
    return Orchestrator(
        RoutingFrontend(),
        "test",
        event_log=event_log,
        intake=Hooks((intake,)) if intake else None,
        recovery=Hooks((recovery,)) if recovery else None,
    )


def _pending(orch: Orchestrator) -> dict[str, PendingTurn]:
    return {entry.turn_id: entry for entry in orch._journal.pending()}


class TestClaim:
    async def test_a_claimed_message_skips_the_compaction_ahead_of_it(self, event_log):
        orch = _orch(event_log, intake=Intake(claim=True, dispatch="pending"))
        orch._due_for_compaction = lambda _chat: True
        await orch.on_message(4, "review this")
        await _settle(orch)
        assert [text for _, text, _ in orch._intake.items[0].dispatched] == [
            "review this"
        ]

    async def test_an_unclaimed_message_compacts_first_as_before(self, event_log):
        orch = _orch(event_log, intake=Intake(claim=False))
        orch._due_for_compaction = lambda _chat: True
        enqueued = []

        async def record(chat_id, turn):
            enqueued.append(turn.compact)

        orch._enqueue = record
        await orch.on_message(4, "hello")
        assert enqueued == [True, False]

    async def test_a_claim_that_raises_reaches_the_frontend(self, event_log):
        orch = _orch(event_log, intake=Intake(claim=RuntimeError("store down")))
        with pytest.raises(RuntimeError, match="store down"):
            await orch.on_message(4, "hello")


class TestDispatch:
    async def test_a_pending_dispatch_keeps_the_entry_and_runs_no_agent(
        self, event_log, tmp_path
    ):
        orch = _orch(event_log, intake=Intake(dispatch="pending"))
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock()
            await orch.on_message(4, "review this")
            await _settle(orch)
        agent.run.assert_not_called()
        (entry,) = _pending(orch).values()
        assert entry.phase == "dispatched"
        assert orch._intake.items[0].dispatched[0][2] == entry.route

    async def test_a_done_dispatch_forgets_the_entry(self, event_log, tmp_path):
        orch = _orch(event_log, intake=Intake(dispatch="done"))
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock()
            await orch.on_message(4, "review this")
            await _settle(orch)
        agent.run.assert_not_called()
        assert _pending(orch) == {}

    async def test_no_answer_runs_the_agent(self, event_log, tmp_path):
        orch = _orch(event_log, intake=Intake(dispatch=None))
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock(return_value=Response(body="answered"))
            await orch.on_message(4, "plain question")
            await _settle(orch)
        agent.run.assert_called_once()

    async def test_a_dispatch_that_raises_fails_the_turn(self, event_log, tmp_path):
        # Closed: the generic failure path parks the turn. No agent reply.
        orch = _orch(event_log, intake=Intake(dispatch=PermissionError("denied")))
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock()
            await orch.on_message(4, "review this")
            await _settle(orch)
        agent.run.assert_not_called()
        assert _pending(orch) == {}
        assert orch._journal.parked()


class TestCancel:
    async def test_cancel_forgets_the_hooks_turns(self, event_log):
        orch = _orch(event_log, intake=Intake(cancel=["t-held"]))
        orch._journal.record(
            PendingTurn(chat_id=4, text="held", route={}, turn_id="t-held")
        )
        assert await orch.abort(4) is True
        assert _pending(orch) == {}

    async def test_nothing_cancelled_and_nothing_running_is_false(self, event_log):
        orch = _orch(event_log, intake=Intake(cancel=[]))
        assert await orch.abort(4) is False


class TestOnFailure:
    async def _fail(self, orch, tmp_path):
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock()
            orch._process = AsyncMock(side_effect=RuntimeError("adapter broke"))
            await orch.on_message(4, "review this")
            await _settle(orch)

    async def test_an_owned_failure_skips_the_generic_retire(self, event_log, tmp_path):
        intake = Intake(failure="keep")
        orch = _orch(event_log, intake=intake)
        orch._frontend.retire_failed_turn = AsyncMock()
        await self._fail(orch, tmp_path)
        orch._frontend.retire_failed_turn.assert_not_called()
        assert len(_pending(orch)) == 1
        assert intake.failures[0][1] == "keep"

    async def test_park_parks_and_forgets(self, event_log, tmp_path):
        orch = _orch(event_log, intake=Intake(failure="park"))
        orch._frontend.retire_failed_turn = AsyncMock()
        await self._fail(orch, tmp_path)
        orch._frontend.retire_failed_turn.assert_not_called()
        assert _pending(orch) == {}
        assert orch._journal.parked()

    async def test_an_unowned_failure_takes_the_generic_path(self, event_log, tmp_path):
        orch = _orch(event_log, intake=Intake(failure=None))
        orch._frontend.retire_failed_turn = AsyncMock()
        await self._fail(orch, tmp_path)
        orch._frontend.retire_failed_turn.assert_called_once()


class Recovery:
    def __init__(self, owned=(), hand_back=False):
        self._owned, self._hand_back = set(owned), hand_back
        self.calls: list[tuple[str, frozenset[int]]] = []

    def owned(self):
        return self._owned

    async def resume(self, journal, replay):
        self.calls.append(("resume", frozenset()))
        if self._hand_back:
            for entry in journal.pending():
                if entry.turn_id == "t-back":
                    await replay(entry)

    async def tick(self, journal, replay, busy):
        self.calls.append(("tick", frozenset(busy)))
        if self._hand_back:
            for entry in journal.pending():
                await replay(entry)


class TestRecovery:
    def _record(self, orch, turn_id):
        orch._journal.record(
            PendingTurn(
                chat_id=4,
                text=turn_id,
                route={"channel": "C1"},
                turn_id=turn_id,
                recorded_at=time.time(),
            )
        )

    async def test_owned_entries_are_not_replayed(self, event_log, tmp_path):
        recovery = Recovery(owned={"t-owned"})
        orch = _orch(event_log, recovery=recovery)
        self._record(orch, "t-owned")
        with patch("claude_on_the_fly.orchestrator.agent") as agent:
            agent.run = AsyncMock(return_value=Response(body="x"))
            assert await orch.resume_pending() == (0, 0)
        assert recovery.calls == [("resume", frozenset())]
        assert set(_pending(orch)) == {"t-owned"}

    async def test_a_handed_back_entry_replays_once(self, event_log, tmp_path):
        orch = _orch(event_log, recovery=Recovery(hand_back=True))
        self._record(orch, "t-back")
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock(return_value=Response(body="answered"))
            assert await orch.resume_pending() == (0, 0)
            await _settle(orch)
        agent.run.assert_called_once()

    async def test_tick_runs_on_the_idle_loop_with_busy_chats(self, event_log):
        recovery = Recovery()
        orch = _orch(event_log, recovery=recovery)
        busy = asyncio.get_running_loop().create_future()
        orch._running[9] = asyncio.ensure_future(busy)
        await orch.recovery_tick()
        busy.cancel()
        assert recovery.calls == [("tick", frozenset({9}))]

    async def test_a_tick_hands_a_turn_back_to_the_agent(self, event_log, tmp_path):
        orch = _orch(event_log, recovery=Recovery(hand_back=True))
        self._record(orch, "t-late")
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock(return_value=Response(body="answered"))
            await orch.recovery_tick()
            await _settle(orch)
        agent.run.assert_called_once()

    async def test_a_tick_still_running_skips_the_next(self, event_log):
        recovery = Recovery()
        orch = _orch(event_log, recovery=recovery)
        async with orch._recovery_lock:
            await orch.recovery_tick()
        assert recovery.calls == []

    async def test_no_hooks_means_no_tick_work(self, event_log):
        orch = _orch(event_log)
        await orch.recovery_tick()


class NewIntake:
    def __init__(self, *, suffix="", after_record=None):
        self._suffix, self._after = suffix, after_record
        self.recorded: list[str] = []
        self.suffix_for: list[str] = []

    def after_record(self, entry):
        self.recorded.append(entry.turn_id)
        if self._after:
            raise self._after

    def prompt_suffix(self, turn_id):
        self.suffix_for.append(turn_id)
        return self._suffix


class TestAfterRecordAndPromptSuffix:
    async def test_after_record_sees_the_entry_the_turn_runs_under(
        self, event_log, tmp_path
    ):
        intake = NewIntake()
        orch = _orch(event_log, intake=intake)
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock(return_value=Response(body="answered"))
            await orch.on_message(4, "hello")
            await _settle(orch)
        assert len(intake.recorded) == 1
        assert intake.recorded == intake.suffix_for

    async def test_after_record_that_raises_refuses_and_forgets_the_entry(
        self, event_log, tmp_path
    ):
        intake = NewIntake(after_record=PermissionError("readback unavailable"))
        orch = _orch(event_log, intake=intake)
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock()
            with pytest.raises(PermissionError, match="readback"):
                await orch.on_message(4, "hello")
            await _settle(orch)
        agent.run.assert_not_called()
        assert _pending(orch) == {}

    async def test_the_suffix_reaches_the_agent_prompt(self, event_log, tmp_path):
        intake = NewIntake(suffix="\n\n[handoff note]")
        orch = _orch(event_log, intake=intake)
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock(return_value=Response(body="answered"))
            await orch.on_message(4, "plain question")
            await _settle(orch)
        prompt = agent.run.call_args.args[2]
        assert prompt.startswith("plain question\n\n[handoff note]")
        assert len(intake.suffix_for) == 1

    async def test_no_hooks_leave_the_prompt_as_it_was(self, event_log, tmp_path):
        orch = _orch(event_log)
        with (
            patch("claude_on_the_fly.orchestrator.DATA_DIR", tmp_path),
            patch("claude_on_the_fly.orchestrator.agent") as agent,
        ):
            agent.run = AsyncMock(return_value=Response(body="answered"))
            await orch.on_message(4, "plain question")
            await _settle(orch)
        assert agent.run.call_args.args[2].startswith("plain question")
        assert "[handoff note]" not in agent.run.call_args.args[2]


class Life:
    def __init__(self, name, calls, start_error=None):
        self.name, self.calls, self.start_error = name, calls, start_error

    async def on_start(self):
        self.calls.append(("start", self.name))
        if self.start_error:
            raise self.start_error

    def on_stop(self):
        self.calls.append(("stop", self.name))


def _run_stub(monkeypatch, calls, *, intake_error=None, recovery_error=None):
    from unittest.mock import MagicMock

    from claude_on_the_fly import extensions

    def load(kind, context):
        errors = {extensions.INTAKE: intake_error, extensions.RECOVERY: recovery_error}
        return Hooks((Life(kind.key, calls, errors.get(kind)),))

    monkeypatch.setattr(extensions, "load", load)
    monkeypatch.setattr(
        orchestrator_mod,
        "_start_sandbox",
        AsyncMock(return_value=(None, None, None)),
    )
    stub = MagicMock()
    stub.describe = lambda: {}
    stub.stop = AsyncMock()

    async def start(_on_message):
        calls.append(("frontend", "start"))
        await asyncio.sleep(3600)

    stub.start = start
    original_wait = asyncio.Event.wait

    async def stop_immediately(self):
        self.set()
        return await original_wait(self)

    monkeypatch.setattr(asyncio.Event, "wait", stop_immediately)
    return stub


class TestRunLifecycle:
    async def test_run_starts_the_hooks_before_the_frontend_and_stops_them(
        self, monkeypatch
    ):
        calls: list[tuple[str, str]] = []
        await orchestrator_mod.run(_run_stub(monkeypatch, calls), "test")
        assert calls[:2] == [("start", "intake"), ("start", "recovery")]
        assert calls[-2:] == [("stop", "intake"), ("stop", "recovery")]

    async def test_a_hook_that_cannot_start_stops_the_daemon(self, monkeypatch):
        from claude_on_the_fly.extensions import ExtensionError

        calls: list[tuple[str, str]] = []
        stub = _run_stub(monkeypatch, calls, intake_error=RuntimeError("no store"))
        with pytest.raises(ExtensionError, match="no store"):
            await orchestrator_mod.run(stub, "test")
        assert ("frontend", "start") not in calls

    async def test_a_recovery_hook_that_cannot_start_stops_the_intake_hook(
        self, monkeypatch
    ):
        """The intake hook already started, so the failed start must undo it."""
        from claude_on_the_fly.extensions import ExtensionError

        calls: list[tuple[str, str]] = []
        stub = _run_stub(monkeypatch, calls, recovery_error=RuntimeError("no db"))
        with pytest.raises(ExtensionError, match="no db"):
            await orchestrator_mod.run(stub, "test")
        assert calls[-1] == ("stop", "intake")
        assert ("frontend", "start") not in calls
