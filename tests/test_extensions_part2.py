"""Part 2 of the extension hooks: Slack route and event hooks, the lifecycle on
every kind, the newer intake methods, and how versions stay compatible."""

import logging
import sys
import types

import pytest

from claude_on_the_fly import extensions
from claude_on_the_fly.extensions import ExtensionContext, ExtensionError, Hooks

CONTEXT = ExtensionContext(platform="slack", frontend=None)


@pytest.fixture
def plugin_module(monkeypatch):
    module = types.ModuleType("cotf_test_plugin_2")
    monkeypatch.setitem(sys.modules, "cotf_test_plugin_2", module)
    return module


def _configure(monkeypatch, kind, value):
    monkeypatch.setattr(
        extensions.settings,
        "get",
        lambda name, default="": value if name == kind.env else default,
    )


class TestKinds:
    def test_the_slack_route_and_event_kinds_exist(self):
        assert extensions.SLACK_ROUTE.path == "extensions.slack_route"
        assert extensions.SLACK_EVENT.path == "extensions.slack_event"

    @pytest.mark.parametrize(
        "kind",
        [
            extensions.INTAKE,
            extensions.RECOVERY,
            extensions.JOBS,
            extensions.SLACK_SUGGESTION,
        ],
    )
    def test_a_hook_written_for_version_1_still_loads(
        self, monkeypatch, plugin_module, kind
    ):
        plugin_module.HOOK = types.SimpleNamespace(api_version=1)
        _configure(monkeypatch, kind, "cotf_test_plugin_2:HOOK")
        assert extensions.load(kind, CONTEXT).items == (plugin_module.HOOK,)

    def test_a_hook_newer_than_this_build_refuses_to_load(
        self, monkeypatch, plugin_module
    ):
        newer = extensions.INTAKE.version + 1
        plugin_module.HOOK = types.SimpleNamespace(api_version=newer)
        _configure(monkeypatch, extensions.INTAKE, "cotf_test_plugin_2:HOOK")
        with pytest.raises(ExtensionError, match=f"version {newer}"):
            extensions.load(extensions.INTAKE, CONTEXT)


class Life:
    def __init__(self, *, start=None, stop=None, is_async=False):
        self._start, self._stop, self.calls = start, stop, []
        if is_async:
            self.on_start, self.on_stop = self._async_start, self._async_stop
        else:
            self.on_start, self.on_stop = self._sync_start, self._sync_stop

    def _sync_start(self):
        self.calls.append("start")
        if self._start:
            raise self._start

    def _sync_stop(self):
        self.calls.append("stop")
        if self._stop:
            raise self._stop

    async def _async_start(self):
        self._sync_start()

    async def _async_stop(self):
        self._sync_stop()


class TestLifecycle:
    @pytest.mark.parametrize("is_async", [False, True])
    async def test_start_and_stop_run_in_config_order(self, is_async):
        first, second = Life(is_async=is_async), Life(is_async=is_async)
        hooks = Hooks((first, second))
        await hooks.start()
        await hooks.stop()
        assert first.calls == second.calls == ["start", "stop"]

    async def test_a_start_that_raises_stops_startup(self):
        broken, later = Life(start=RuntimeError("no ledger")), Life()
        with pytest.raises(ExtensionError, match="no ledger"):
            await Hooks((broken, later)).start()
        assert later.calls == []

    async def test_a_stop_that_raises_is_logged_and_the_rest_still_stop(self, caplog):
        broken, later = Life(stop=RuntimeError("socket gone")), Life()
        with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.extensions"):
            await Hooks((broken, later)).stop()
        assert later.calls == ["stop"]
        assert "on_stop raised" in caplog.text

    async def test_a_hook_without_lifecycle_methods_is_skipped(self):
        await Hooks((types.SimpleNamespace(),)).start()
        await Hooks((types.SimpleNamespace(),)).stop()


class Route:
    def __init__(self, *, restore=False, error=None):
        self._restore, self._error, self.calls = restore, error, []

    def record(self, chat_id, source, *, has_forwards, reply_suppressed):
        self.calls.append(("record", chat_id, source["ts"], reply_suppressed))
        if self._error:
            raise self._error

    def annotate(self, chat_id, message_ts, route):
        route["seen"] = message_ts

    def restore(self, chat_id, channel, message_ts, route):
        if self._error:
            raise self._error
        return self._restore

    def forget(self, chat_id):
        self.calls.append(("forget", chat_id))


class TestRoutePolicy:
    def test_annotate_lets_each_hook_add_to_the_route(self):
        route: dict = {}
        Hooks((Route(),)).annotate(1, "9.0", route)
        assert route == {"seen": "9.0"}

    def test_restore_suppresses_when_any_hook_says_so(self):
        hooks = Hooks((Route(restore=False), Route(restore=True)))
        assert hooks.restore(1, "C1", "9.0", {}) is True
        assert Hooks((Route(),)).restore(1, "C1", "9.0", {}) is False

    def test_a_route_hook_that_raises_fails_closed(self):
        broken = Route(error=PermissionError("binding changed"))
        with pytest.raises(PermissionError):
            Hooks((broken,)).restore(1, "C1", "9.0", {})
        with pytest.raises(PermissionError):
            Hooks((broken,)).record(
                1, {"ts": "9.0"}, has_forwards=False, reply_suppressed=False
            )

    def test_forget_reaches_every_hook(self):
        first, second = Route(), Route()
        Hooks((first, second)).forget(7)
        assert first.calls == second.calls == [("forget", 7)]


class Handler:
    def __init__(self, answer=False):
        self.answer, self.seen = answer, []

    async def pre_dispatch(self, event):
        self.seen.append(event.stage)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _event(stage="received"):
    return extensions.SlackEvent(stage=stage, event={}, channel="C1", ts="9.0")


class TestEventPolicy:
    async def test_the_first_hook_that_handles_the_event_wins(self):
        first, second = Handler(answer=True), Handler(answer=True)
        assert await Hooks((first, second)).pre_dispatch(_event()) is True
        assert second.seen == []

    async def test_no_hook_handles_it_and_ingest_goes_on(self):
        assert await Hooks((Handler(),)).pre_dispatch(_event()) is False

    async def test_an_event_hook_that_raises_fails_closed(self):
        with pytest.raises(RuntimeError):
            await Hooks((Handler(answer=RuntimeError("alert store")),)).pre_dispatch(
                _event()
            )

    def test_mark_processed_defaults_to_nothing(self):
        _event().mark_processed()


class NewIntake:
    def __init__(self, suffix="", error=None):
        self._suffix, self._error, self.recorded = suffix, error, []

    def after_record(self, entry):
        self.recorded.append(entry)
        if self._error:
            raise self._error

    def prompt_suffix(self, turn_id):
        return self._suffix


class TestNewIntakeMethods:
    def test_prompt_suffixes_join_in_config_order(self):
        hooks = Hooks((NewIntake("\nA"), NewIntake("\nB"), types.SimpleNamespace()))
        assert hooks.prompt_suffix("t1") == "\nA\nB"

    def test_after_record_that_raises_fails_closed(self):
        with pytest.raises(PermissionError):
            Hooks((NewIntake(error=PermissionError("readback")),)).after_record("e")

    def test_a_version_1_intake_hook_has_neither_and_still_works(self):
        hooks = Hooks((types.SimpleNamespace(api_version=1),))
        hooks.after_record("e")
        assert hooks.prompt_suffix("t1") == ""
