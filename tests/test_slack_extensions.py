"""The suggestion-press hook: where it runs, and that it fails closed."""

from __future__ import annotations

import logging

import pytest

from claude_on_the_fly import extensions
from claude_on_the_fly.extensions import Hooks
from claude_on_the_fly.slack import _session_key
from tests.test_slack import frontend as slack_frontend
from tests.test_slack_gaps import _suggestion_tap


class Seen:
    def __init__(self, frontend, answer=True):
        self.frontend, self.answer = frontend, answer
        self.presses = []
        self.registered_before = None
        self.recorded_before = None

    async def before_record(self, press):
        self.presses.append(press)
        self.registered_before = press.chat_id in self.frontend._workspace_names
        key = (press.channel, press.message_ts, press.block_id)
        self.recorded_before = self.frontend._press_seen(key)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


# The shared Slack fixture, under the name these tests use.
frontend = slack_frontend


def _tap_ready(frontend):
    frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
    frontend._suggestion_labels[("C1", "99.1", "")] = ["what can you do?"]


async def test_the_hook_runs_after_registration_and_before_the_ledger(frontend):
    _tap_ready(frontend)
    hook = Seen(frontend)
    frontend.suggestion_hooks = Hooks((hook,))
    await frontend._on_suggestion_action(_suggestion_tap())
    (press,) = hook.presses
    assert (press.channel, press.message_ts, press.sender_id) == (
        "C1",
        "99.1",
        "U_ALLOWED",
    )
    assert hook.registered_before is True
    assert hook.recorded_before is False
    frontend._on_message.assert_awaited_once()


async def test_a_refused_press_sends_nothing(frontend, caplog):
    _tap_ready(frontend)
    frontend.suggestion_hooks = Hooks((Seen(frontend, answer=False),))
    with caplog.at_level(logging.WARNING):
        await frontend._on_suggestion_action(_suggestion_tap())
    frontend._on_message.assert_not_awaited()
    assert "button refused-by-hook" in caplog.text


async def test_a_hook_that_raises_refuses_the_press(frontend):
    _tap_ready(frontend)
    broken = Seen(frontend, answer=PermissionError("menu readback unavailable"))
    frontend.suggestion_hooks = Hooks((broken,))
    await frontend._on_suggestion_action(_suggestion_tap())
    frontend._on_message.assert_not_awaited()


async def test_no_hook_dispatches_as_before(frontend):
    _tap_ready(frontend)
    assert frontend.suggestion_hooks.empty
    await frontend._on_suggestion_action(_suggestion_tap())
    frontend._on_message.assert_awaited_once()


async def test_start_loads_the_hooks_first_and_a_bad_one_stops_it(
    frontend,
    monkeypatch,
):
    seen = []

    def load(kind, context):
        seen.append((kind, context.platform, context.frontend))
        raise extensions.ExtensionError("extensions.slack_suggestion: cannot load")

    monkeypatch.setattr(extensions, "load", load)
    before = frontend._on_message
    with pytest.raises(extensions.ExtensionError):
        await frontend.start(on_message=lambda *_a, **_k: None)
    assert seen == [(extensions.SLACK_SUGGESTION, "slack", frontend)]
    assert frontend._on_message is before  # start stopped before wiring anything
