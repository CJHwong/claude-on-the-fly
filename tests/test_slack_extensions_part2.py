"""Slack route, Slack event and lifecycle hooks at their frontend call sites."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_on_the_fly import extensions
from claude_on_the_fly.extensions import Hooks
from claude_on_the_fly.slack import _session_key
from tests.test_slack_hardening import _human_event
from tests.test_slack_parser import _make_frontend

DM = _session_key("D1", "1781239423.701139")


def _frontend():
    return _make_frontend(allowed_user_ids={"U_ALLOWED"})


class Route:
    def __init__(self, *, restore=False, error=None):
        self._restore, self._error, self.calls = restore, error, []

    def record(self, chat_id, source, *, has_forwards, reply_suppressed):
        self.calls.append(("record", chat_id, source["ts"], reply_suppressed))

    def annotate(self, chat_id, message_ts, route):
        route["annotated"] = message_ts

    def restore(self, chat_id, channel, message_ts, route):
        self.calls.append(("restore", chat_id, channel, message_ts))
        if self._error:
            raise self._error
        return self._restore

    def forget(self, chat_id):
        self.calls.append(("forget", chat_id))


class TestRoute:
    async def test_a_message_that_becomes_a_turn_is_recorded_with_its_source(self):
        fe, route = _frontend(), Route()
        fe.route_hooks = Hooks((route,))
        await fe._ingest_event(_human_event())
        fe._on_message.assert_awaited_once()
        assert route.calls == [("record", DM, "1781239423.701139", False)]

    async def test_route_for_carries_what_the_hook_adds(self):
        fe = _frontend()
        fe.route_hooks = Hooks((Route(),))
        await fe._ingest_event(_human_event())
        assert fe.route_for(DM)["annotated"] == "1781239423.701139"

    def test_restore_can_suppress_the_reply(self):
        fe, route = _frontend(), Route(restore=True)
        fe.route_hooks = Hooks((route,))
        fe.restore_route(7, {"channel": "C1", "thread_ts": "1.0", "message_ts": "2.0"})
        assert route.calls == [("restore", 7, "C1", "2.0")]
        assert list(fe._pending_reply_suppressed[7]) == [True]

    def test_a_restore_that_raises_refuses_the_route(self):
        fe = _frontend()
        fe.route_hooks = Hooks((Route(error=PermissionError("binding changed")),))
        with pytest.raises(PermissionError):
            fe.restore_route(
                7, {"channel": "C1", "thread_ts": "1.0", "message_ts": "2.0"}
            )

    def test_forget_runs_when_the_session_is_dropped(self):
        fe, route = _frontend(), Route()
        fe.route_hooks = Hooks((route,))
        fe._forget_session(7)
        assert route.calls == [("forget", 7)]

    async def test_no_route_hooks_route_as_before(self):
        fe = _frontend()
        await fe._ingest_event(_human_event())
        assert "annotated" not in fe.route_for(DM)


class Stages:
    def __init__(self, handle_at=None, error_at=None, mark=True):
        self.handle_at, self.error_at, self.mark = handle_at, error_at, mark
        self.seen = []

    async def pre_dispatch(self, event):
        self.seen.append(event)
        if event.stage == self.error_at:
            raise RuntimeError("handler store unavailable")
        if event.stage == self.handle_at:
            if self.mark:
                event.mark_processed()
            return True
        return False


class TestEvent:
    async def test_an_unhandled_message_passes_every_stage_in_order(self):
        fe, hook = _frontend(), Stages()
        fe.event_hooks = Hooks((hook,))
        await fe._ingest_event(_human_event())
        assert [e.stage for e in hook.seen] == ["received", "parsed", "admitted"]
        parsed = hook.seen[1]
        assert (parsed.sender_id, parsed.text, parsed.channel_type) == (
            "U_ALLOWED",
            "hello",
            "im",
        )
        fe._on_message.assert_awaited_once()

    @pytest.mark.parametrize("stage", ["received", "parsed", "admitted"])
    async def test_a_handled_event_stops_ingest_and_can_mark_it(self, stage):
        fe, hook = _frontend(), Stages(handle_at=stage)
        fe.event_hooks = Hooks((hook,))
        await fe._ingest_event(_human_event())
        fe._on_message.assert_not_awaited()
        assert fe._is_processed("D1", "1781239423.701139")

    async def test_a_handled_event_left_unmarked_stays_unprocessed(self):
        fe = _frontend()
        fe.event_hooks = Hooks((Stages(handle_at="admitted", mark=False),))
        await fe._ingest_event(_human_event())
        fe._on_message.assert_not_awaited()
        assert not fe._is_processed("D1", "1781239423.701139")

    async def test_a_sender_the_gates_refuse_never_reaches_admitted(self):
        fe, hook = _frontend(), Stages()
        fe.event_hooks = Hooks((hook,))
        await fe._ingest_event(_human_event(user="U_STRANGER"))
        assert [e.stage for e in hook.seen] == ["received", "parsed"]

    async def test_an_event_hook_that_raises_keeps_the_event_for_retry(self):
        fe = _frontend()
        fe.event_hooks = Hooks((Stages(error_at="received"),))
        # Kept for retry, then re-raised so Bolt logs its own line.
        with pytest.raises(RuntimeError, match="handler store unavailable"):
            await fe._ingest_event(_human_event())
        fe._on_message.assert_not_awaited()
        assert len(fe._failed_events) == 1


class Life:
    def __init__(self, name, calls):
        self.name, self.calls = name, calls

    def on_start(self):
        self.calls.append(("start", self.name))

    async def on_stop(self):
        self.calls.append(("stop", self.name))


class TestLifecycle:
    async def test_start_starts_each_slack_kind_and_a_closed_socket_stops_them(
        self, monkeypatch
    ):
        fe, calls = _frontend(), []
        loaded = []

        def load(kind, context):
            loaded.append(kind)
            return Hooks((Life(kind.key, calls),))

        monkeypatch.setattr(extensions, "load", load)
        monkeypatch.setattr(fe, "_open_press_ledger", lambda: None)
        handler = MagicMock()
        handler.client.message_listeners = []
        handler.start_async = AsyncMock(side_effect=RuntimeError("socket closed"))
        monkeypatch.setattr(
            "claude_on_the_fly.slack.AsyncSocketModeHandler", lambda *a: handler
        )
        monkeypatch.setattr("claude_on_the_fly.recover.serve", AsyncMock())
        with pytest.raises(RuntimeError, match="socket closed"):
            await fe.start(on_message=AsyncMock())
        assert loaded == [
            extensions.SLACK_SUGGESTION,
            extensions.SLACK_ROUTE,
            extensions.SLACK_EVENT,
        ]
        kinds = ["slack_suggestion", "slack_route", "slack_event"]
        assert calls == [("start", k) for k in kinds] + [("stop", k) for k in kinds]

    async def test_stop_stops_the_hooks(self):
        fe, calls = _frontend(), []
        fe.event_hooks = Hooks((Life("slack_event", calls),))
        await fe.stop()
        assert calls == [("stop", "slack_event")]
