"""Gap tests for slack: the fail-closed edges of interactions and ingestion.

Slack payloads are client-supplied. Each test here pins one refusal (wrong
workspace, wrong channel, stale or foreign menu, own echo, exhausted quota)
and asserts the action did NOT happen, plus the few accept paths that make
the refusals meaningful.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_on_the_fly import slack as slack_mod
from claude_on_the_fly import taint
from claude_on_the_fly.agent import Response
from claude_on_the_fly.slack import _session_key
from tests import test_slack as _slack_tests
from tests.test_slack_parser import _bot_event, _make_frontend

# Fixtures reused from the main Slack suite.
frontend = _slack_tests.frontend
bot_frontend = _slack_tests.bot_frontend


@pytest.fixture(autouse=True)
def _slack_logs(caplog):
    caplog.set_level(logging.DEBUG, logger="claude_on_the_fly.slack")


def _messages(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


# --- URL pins ---


@pytest.mark.parametrize(
    "url, expected",
    [
        (None, None),
        ("", None),
        (7, None),
        ("https://hooks.slack.com:99999/x", None),  # unparseable port
        ("https://hooks.slack.com:8443/x", None),
        ("https://user:pw@hooks.slack.com/x", None),
        ("http://hooks.slack.com/x", None),
        ("https:///no-host", None),
        ("https://hooks.slack.com:443/x", "https://hooks.slack.com:443/x"),
        ("https://hooks.slack.com/x", "https://hooks.slack.com/x"),
    ],
)
def test_valid_https_url_refuses_anything_that_could_aim_at_another_host(url, expected):
    assert slack_mod._valid_https_url(url) == expected


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://hooks.slack.com/actions/1", True),
        ("https://evil.example/actions/1", False),
        ("http://hooks.slack.com/actions/1", False),
        (None, False),
    ],
)
def test_response_url_must_be_https_on_the_slack_hooks_host(url, expected):
    assert slack_mod._is_response_url(url) is expected


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://files.slack.com/f", True),
        ("https://evil.example/f", False),
        ("http://files.slack.com/f", False),
        ("https://files.slack.com:8443/f", False),
    ],
)
def test_the_bearer_token_only_goes_to_https_slack_hosts(url, expected):
    assert slack_mod._is_slack_download_url(url) is expected


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://cdn.example.com/f", True),
        ("https://8.8.8.8/f", True),
        ("https://localhost/f", False),
        ("https://files.localhost/f", False),
        ("https://127.0.0.1/f", False),
        ("https://10.0.0.5/f", False),
        ("https://169.254.169.254/latest", False),
        ("http://cdn.example.com/f", False),
        ("", False),
    ],
)
def test_a_download_redirect_may_not_land_on_a_private_target(url, expected):
    assert slack_mod._is_public_https_url(url) is expected


# --- which workspace a payload claims ---


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"team_id": "T1", "team": "T2", "user_team": "T3"}, {"T1", "T2", "T3"}),
        ({"team": {"id": "T1"}}, {"T1"}),
        ({"team": {"id": ""}}, set()),
        ({"team": {"id": 5}}, set()),
        ({"user": {"team_id": "T2", "team": "T3"}}, {"T2", "T3"}),
        ({"user": {"team_id": "", "team": None}}, set()),
        ({"user": "U1"}, set()),
        (
            {"authorizations": [{"team_id": "T4"}, "junk", {"team_id": ""}, {}]},
            {"T4"},
        ),
        ({"authorizations": "not a list"}, set()),
    ],
)
def test_payload_team_ids_collects_every_claim_across_shapes(payload, expected):
    assert slack_mod._payload_team_ids(payload) == expected


def test_a_bound_install_accepts_a_payload_that_asserts_no_team_unless_required(
    frontend, caplog
):
    frontend._team_id = "T1"
    payload = {"type": "message", "channel": "C1", "user": {"id": "U1"}}
    with caplog.at_level(logging.WARNING, logger=slack_mod.logger.name):
        assert frontend._team_ok(payload) is True
        assert frontend._team_ok(payload) is True
    # Accepted, but not silently -- and once per process, not per message.
    warnings = [r for r in caplog.records if "no team_id accepted" in r.getMessage()]
    assert len(warnings) == 1
    assert "bound team T1" in warnings[0].getMessage()
    assert "channel=C1" in warnings[0].getMessage()
    assert frontend._team_ok({"user": {"id": "U1"}}, require=True) is False


def test_an_unbound_install_warns_once_that_payloads_are_not_team_checked(
    frontend, caplog
):
    frontend._team_id = ""
    payload = {"type": "message", "channel": "C1", "user": {"id": "U1"}}
    with caplog.at_level(logging.WARNING, logger=slack_mod.logger.name):
        assert frontend._team_ok(payload) is True
        assert frontend._team_ok(payload, require=True) is True
    warnings = [r for r in caplog.records if "no team binding" in r.getMessage()]
    assert len(warnings) == 1
    assert "channel=C1" in warnings[0].getMessage()


def test_a_foreign_team_drop_names_the_event_and_never_its_text(frontend, caplog):
    frontend._team_id = "T1"
    event = {
        "type": "message",
        "subtype": "bot_message",
        "channel": "C9",
        "user": "U9",
        "team": "T2",
        "text": "secret customer words",
    }
    with caplog.at_level(logging.WARNING, logger=slack_mod.logger.name):
        assert frontend._team_ok(event) is False
    line = caplog.records[-1].getMessage()
    assert "['T2']" in line and "bound team T1" in line
    assert "type=message" in line and "subtype=bot_message" in line
    assert "channel=C9" in line and "user=U9" in line
    assert "secret customer words" not in line


def test_a_foreign_team_drop_reads_nested_interaction_fields(frontend, caplog):
    frontend._team_id = "T1"
    body = {
        "type": "block_actions",
        "team": {"id": "T2"},
        "channel": {"id": "C9"},
        "user": {"id": "U9", "team_id": "T2"},
    }
    with caplog.at_level(logging.WARNING, logger=slack_mod.logger.name):
        assert frontend._team_ok(body, require=True) is False
    line = caplog.records[-1].getMessage()
    assert "type=block_actions" in line and "subtype=-" in line
    assert "channel=C9" in line and "user=U9" in line


# --- quotas and trigger dedupe ---


def test_a_sender_with_no_identity_has_no_quota(frontend):
    assert frontend._sender_quota_ok("") is False


def test_old_turns_age_out_of_the_sender_quota(frontend):
    window = slack_mod.PER_SENDER_TURN_WINDOW_SECONDS
    full = [time.monotonic() - window - 1] * slack_mod.PER_SENDER_TURN_LIMIT
    frontend._sender_turn_times["U1"] = deque(full)
    assert frontend._sender_quota_ok("U1") is True
    assert len(frontend._sender_turn_times["U1"]) == 0


def test_recent_turns_fill_the_sender_quota(frontend):
    now = time.monotonic()
    frontend._sender_turn_times["U1"] = deque([now] * slack_mod.PER_SENDER_TURN_LIMIT)
    assert frontend._sender_quota_ok("U1") is False


def test_charging_a_turn_drops_aged_entries_then_records_this_one(frontend):
    window = slack_mod.PER_SENDER_TURN_WINDOW_SECONDS
    frontend._sender_turn_times["U1"] = deque([time.monotonic() - window - 1])
    frontend._charge_turn(_session_key("C1", "t1"), "U1")
    assert len(frontend._sender_turn_times["U1"]) == 1
    assert frontend._reply_counts[_session_key("C1", "t1")] == 1


@pytest.mark.parametrize("sender", ["", "U_STRANGER"])
def test_a_button_turn_from_a_sender_who_may_not_trigger_is_refused(frontend, sender):
    assert frontend._admit_button_turn(None, sender) == "not authorized"


def test_an_allowed_sender_with_headroom_is_admitted(frontend):
    assert frontend._admit_button_turn(None, "U_ALLOWED") is None


def test_an_empty_trigger_id_cannot_be_deduped_and_is_let_through(frontend):
    assert frontend._claim_trigger("") is True
    assert frontend._claim_trigger("") is True
    assert not frontend._seen_triggers


def test_a_redelivered_trigger_is_refused_but_an_expired_one_is_forgotten(frontend):
    frontend._seen_triggers["old"] = (
        time.monotonic() - slack_mod.TRIGGER_DEDUPE_TTL_SECONDS - 1
    )
    assert frontend._claim_trigger("new") is True
    assert "old" not in frontend._seen_triggers
    assert frontend._claim_trigger("new") is False


def test_the_trigger_ledger_stays_bounded(frontend, monkeypatch):
    monkeypatch.setattr(slack_mod, "TRIGGER_DEDUPE_CAP", 2)
    for trigger in ("a", "b", "c"):
        assert frontend._claim_trigger(trigger) is True
    assert list(frontend._seen_triggers) == ["b", "c"]


# --- bot policy cache ---


def test_an_invalid_policy_table_is_logged_once_and_drops_the_bot(frontend, caplog):
    frontend._pinned_bot_policies = ["not", "a", "mapping"]
    first = frontend._bot_policy("B1")
    second = frontend._bot_policy("B1")
    assert first is second is slack_mod._INVALID_BOT_POLICY
    assert _messages(caplog).count("invalid bot_policies") == 1


# --- approval clicks ---


def _approval_body(**overrides) -> dict:
    body = {
        "user": {"id": "U_ALLOWED"},
        "channel": {"id": "C1"},
        "message": {"ts": "1.0"},
        "actions": [{"action_id": "cotf-grant", "value": "abc"}],
    }
    body.update(overrides)
    return body


async def test_an_approval_click_from_another_workspace_is_ignored(frontend):
    frontend._team_id = "T1"
    future = asyncio.get_running_loop().create_future()
    frontend._pending_approvals["abc"] = future
    await frontend._on_approval_action(_approval_body())  # asserts no team at all
    await frontend._on_approval_action(_approval_body(team={"id": "T9"}))
    assert not future.done()


async def test_an_approval_click_naming_another_team_than_the_card_is_ignored(
    frontend, caplog
):
    future = asyncio.get_running_loop().create_future()
    frontend._pending_approvals["abc"] = future
    frontend._pending_approval_context["abc"] = ("C1", "1.0", "T1")
    await frontend._on_approval_action(_approval_body(team={"id": "T2"}))
    assert not future.done()
    assert "card was posted for T1" in _messages(caplog)


async def test_an_approval_click_from_the_card_that_asked_grants(frontend):
    future = asyncio.get_running_loop().create_future()
    frontend._pending_approvals["abc"] = future
    frontend._pending_approval_context["abc"] = ("C1", "1.0", "T1")
    await frontend._on_approval_action(_approval_body(team={"id": "T1"}))
    assert future.result() is True


# --- suggestion taps ---


def _suggestion_tap(**overrides) -> dict:
    body = {
        "user": {"id": "U_ALLOWED", "name": "hoss"},
        "channel": {"id": "C1"},
        "message": {"ts": "99.1", "text": "hello", "thread_ts": "t1"},
        "actions": [
            {
                "action_id": "cotf-sugg:0",
                "block_id": "",
                "text": {"type": "plain_text", "text": "what can you do?"},
            }
        ],
    }
    body.update(overrides)
    return body


async def test_a_suggestion_tap_from_another_workspace_sends_nothing(frontend):
    frontend._team_id = "T1"
    await frontend._on_suggestion_action(_suggestion_tap())
    frontend._on_message.assert_not_awaited()


async def test_a_tap_beyond_the_stored_menu_is_dropped(frontend, caplog):
    frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
    frontend._suggestion_labels[("C1", "99.1", "")] = ["only one"]
    body = _suggestion_tap()
    body["actions"][0]["action_id"] = "cotf-sugg:5"
    await frontend._on_suggestion_action(body)
    frontend._on_message.assert_not_awaited()
    assert "outside the stored menu" in _messages(caplog)


async def test_a_tap_on_a_menu_somebody_else_authored_is_ignored(frontend, caplog):
    frontend._sessions[_session_key("C1", "t1")] = ("C1", "t1")
    body = _suggestion_tap()
    body["message"]["user"] = "U_SOMEONE_ELSE"
    await frontend._on_suggestion_action(body)
    frontend._on_message.assert_not_awaited()
    assert "not this app" in _messages(caplog)


@pytest.mark.parametrize(
    "action_id, expected",
    [("cotf-sugg:3", 3), ("cotf-sugg", -1), ("cotf-sugg:x", -1), ("", -1)],
)
def test_suggestion_index_is_minus_one_when_unparseable(action_id, expected):
    assert slack_mod.SlackFrontend._suggestion_index(action_id) == expected


def test_a_menu_with_no_buttons_stores_no_labels(frontend):
    blocks = [
        {"type": "actions", "block_id": "b1", "elements": []},
        {"type": "section"},
    ]
    frontend._remember_suggestion_labels("C1", "1.0", blocks)
    assert not frontend._suggestion_labels


def test_the_label_store_evicts_the_oldest_menu_at_the_cap(frontend, monkeypatch):
    monkeypatch.setattr(slack_mod, "SUGGESTION_LABEL_CAP", 2)

    def menu(block_id: str) -> list[dict]:
        return [
            {
                "type": "actions",
                "block_id": block_id,
                "elements": [{"text": {"text": block_id}}],
            }
        ]

    for ts in ("1.0", "2.0", "3.0"):
        frontend._remember_suggestion_labels("C1", ts, menu(f"b{ts}"))
    assert list(frontend._suggestion_labels) == [
        ("C1", "2.0", "b2.0"),
        ("C1", "3.0", "b3.0"),
    ]


async def test_a_menu_whose_display_fails_never_becomes_tappable(frontend, monkeypatch):
    monkeypatch.setattr(slack_mod.slack_decisions, "register", lambda *a: True)
    frontend._app.client.chat_postMessage.return_value = {"ok": True, "ts": "101"}
    body = "Approval: <@U1>\nPublish\nTarget\nDetails"
    text, blocks = slack_mod._reply_messages(
        body, Response(body=body, suggestions=["Publish"])
    )[0]
    frontend._app.client.chat_update = AsyncMock(return_value={"ok": False})
    assert (
        await frontend._post_reply_part("C1", "100", text, blocks, 1, 1)
        == "approval_display_failed"
    )
    frontend._app.client.chat_update = AsyncMock(side_effect=RuntimeError("down"))
    assert (
        await frontend._post_reply_part("C1", "100", text, blocks, 1, 1)
        == "approval_display_failed"
    )
    assert not frontend._suggestion_labels


# --- continue / replay buttons ---


def _button_body(action_id: str, value: str = "C1|t1", **overrides) -> dict:
    body = {
        "user": {"id": "U_ALLOWED", "name": "hoss"},
        "channel": {"id": "C1"},
        "response_url": "https://hooks.slack.com/actions/9",
        "actions": [{"action_id": action_id, "value": value}],
    }
    body.update(overrides)
    return body


async def test_a_continue_click_from_another_workspace_resets_nothing(frontend):
    frontend._team_id = "T1"
    session = _session_key("C1", "t1")
    frontend._reply_counts[session] = 7
    frontend._delete_ephemeral = AsyncMock()
    await frontend._on_continue_action(_button_body(slack_mod.CONTINUE_ACTION_ID))
    assert frontend._reply_counts[session] == 7
    frontend._delete_ephemeral.assert_not_awaited()


async def test_a_replay_click_from_another_workspace_replays_nothing(frontend):
    frontend._team_id = "T1"
    session = _session_key("C1", "t1")
    held = {"ts": "90.0", "text": "hi", "channel": "C1", "thread_ts": "t1"}
    frontend._untagged_msgs[(session, "U_ALLOWED")] = [held]
    frontend._ingest_event = AsyncMock()
    await frontend._on_replay_action(_button_body(slack_mod.REPLAY_ACTION_ID))
    frontend._ingest_event.assert_not_awaited()
    assert frontend._untagged_msgs[(session, "U_ALLOWED")] == [held]


async def test_a_replay_button_cannot_route_to_another_channel(frontend, caplog):
    session = _session_key("C1", "t1")
    held = {"ts": "90.0", "text": "hi", "channel": "C1", "thread_ts": "t1"}
    frontend._untagged_msgs[(session, "U_ALLOWED")] = [held]
    frontend._ingest_event = AsyncMock()
    body = _button_body(slack_mod.REPLAY_ACTION_ID, channel={"id": "C_OTHER"})
    await frontend._on_replay_action(body)
    frontend._ingest_event.assert_not_awaited()
    assert frontend._untagged_msgs[(session, "U_ALLOWED")] == [held]
    assert "pressed in C_OTHER" in _messages(caplog)


def test_a_backlog_message_held_past_the_age_limit_is_not_replayed(frontend, caplog):
    stale = {"ts": "90.0", "channel": "C1"}
    fresh = {"ts": "91.0", "channel": "C1"}
    frontend._backlog_held_at[("C1", "90.0")] = (
        time.monotonic() - slack_mod.BACKLOG_MAX_AGE_SECONDS - 1
    )
    frontend._backlog_held_at[("C1", "91.0")] = time.monotonic()
    assert frontend._fresh_backlog([stale, fresh]) == [fresh]
    assert ("C1", "90.0") not in frontend._backlog_held_at
    assert "dropping stale backlog message C1/90.0" in _messages(caplog)


async def test_a_gated_bot_message_replays_verbatim_and_resets_its_budget(frontend):
    session = _session_key("C1", "t1")
    frontend._reply_counts[session] = 9
    frontend._ingest_event = AsyncMock()
    event = {"ts": "90.0", "thread_ts": "t1", "bot_id": "B1", "text": "alert"}
    await frontend._replay_gated("C1", [event])
    assert frontend._reply_counts[session] == 0
    replayed = frontend._ingest_event.await_args.args[0]
    # Control prefixes are a human privilege; a bot's text is never prefixed.
    assert replayed["text"] == "alert"
    assert replayed is not event
    assert frontend._ingest_event.await_args.kwargs["replayed"] is True


async def test_a_gated_bot_thread_root_resets_the_budget_of_its_own_thread(frontend):
    session = _session_key("C1", "90.0")
    frontend._reply_counts[session] = 9
    frontend._ingest_event = AsyncMock()
    await frontend._replay_gated("C1", [{"ts": "90.0", "bot_profile": {"id": "B1"}}])
    assert frontend._reply_counts[session] == 0


# --- slash commands, shortcut, picker ---


async def test_a_redelivered_slash_command_runs_once(bot_frontend):
    ack, respond = AsyncMock(), AsyncMock()
    command = {"text": "simplify it", "channel_id": "D1", "user_id": "U_A"}
    assert bot_frontend._claim_trigger("trig-1") is True  # first delivery ran
    await bot_frontend._handle_slash_command(
        ack, command, {"trigger_id": "trig-1"}, respond
    )
    ack.assert_awaited_once()
    bot_frontend._on_message.assert_not_awaited()
    bot_frontend._app.client.chat_postMessage.assert_not_awaited()
    respond.assert_not_awaited()


async def test_a_shortcut_from_another_workspace_opens_no_picker(bot_frontend):
    bot_frontend._team_id = "T1"
    bot_frontend._open_skill_picker = AsyncMock()
    ack = AsyncMock()
    await bot_frontend._handle_run_skill_shortcut(
        ack, {"user": {"id": "U_A"}, "channel": {"id": "D1"}, "trigger_id": "t"}
    )
    ack.assert_awaited_once()
    bot_frontend._open_skill_picker.assert_not_awaited()


def _picker_view(metadata: str = "C1:U_A:t1") -> dict:
    return {
        "private_metadata": metadata,
        "state": {
            "values": {
                "skill": {"cof_skill": {"selected_option": {"value": "simplify"}}},
                "args": {"cof_args": {"value": "trim it"}},
            }
        },
    }


async def test_a_picker_submit_from_another_workspace_runs_nothing(bot_frontend):
    bot_frontend._team_id = "T1"
    await bot_frontend._handle_picker_submit(
        AsyncMock(), _picker_view(), {"user": {"id": "U_A"}}
    )
    bot_frontend._on_message.assert_not_awaited()


async def test_a_picker_submit_into_a_full_thread_is_refused_with_a_notice(
    bot_frontend,
):
    session = _session_key("C1", "t1")
    bot_frontend._reply_counts[session] = slack_mod.reply_soft_limit()
    bot_frontend._post_ephemeral_notice = AsyncMock()
    await bot_frontend._handle_picker_submit(
        AsyncMock(), _picker_view(), {"user": {"id": "U_A"}}
    )
    bot_frontend._on_message.assert_not_awaited()
    args = bot_frontend._post_ephemeral_notice.await_args.args
    assert args[:3] == ("C1", "t1", "U_A")
    assert "reply limit" in args[3] and slack_mod.CONTINUE_COMMAND in args[3]


async def test_a_picker_submit_over_the_sender_quota_gets_the_rate_message(
    bot_frontend,
):
    now = time.monotonic()
    bot_frontend._sender_turn_times["U_A"] = deque(
        [now] * slack_mod.PER_SENDER_TURN_LIMIT
    )
    bot_frontend._post_ephemeral_notice = AsyncMock()
    await bot_frontend._handle_picker_submit(
        AsyncMock(), _picker_view("C1:U_A"), {"user": {"id": "U_A"}}
    )
    bot_frontend._on_message.assert_not_awaited()
    assert "Too many turns" in bot_frontend._post_ephemeral_notice.await_args.args[3]


# --- event routing ---


def _frontend_with(**kwargs):
    fe = _make_frontend(**kwargs)
    fe._app.client.chat_postMessage = AsyncMock()
    return fe


async def test_our_own_bot_post_is_never_treated_as_input(caplog):
    fe = _frontend_with(allowed_bot_ids={"B_SELF"})
    fe._own_bot_id = "B_SELF"
    # Even an operator who lists our own bot id as trusted gets no echo.
    await fe._process_event(_bot_event("B_SELF", ts=f"{time.time():.6f}"))
    fe._on_message.assert_not_awaited()
    assert "our own bot post bot_id=B_SELF" in _messages(caplog)


async def test_a_trusted_bot_event_with_a_non_message_subtype_is_skipped(caplog):
    fe = _frontend_with(allowed_bot_ids={"B1"})
    await fe._process_event(
        _bot_event("B1", subtype="message_deleted", ts=f"{time.time():.6f}")
    )
    fe._on_message.assert_not_awaited()
    assert "bot subtype=message_deleted bot_id=B1" in _messages(caplog)


async def test_a_trusted_bot_in_a_dm_the_bot_is_not_part_of_is_skipped(caplog):
    fe = _frontend_with(allowed_bot_ids={"B1"})
    fe._is_bot_token = True
    fe._is_bot_conversation = AsyncMock(return_value=False)
    await fe._process_event(
        _bot_event("B1", channel="D9", channel_type="im", ts=f"{time.time():.6f}")
    )
    fe._on_message.assert_not_awaited()
    fe._is_bot_conversation.assert_awaited_once_with("D9")
    assert "D9 is not a DM the bot is in" in _messages(caplog)


# --- catch-up ---


def test_a_bot_post_with_our_bot_id_is_our_own_post():
    fe = _frontend_with()
    fe._own_bot_id = "B_SELF"
    fe._app_id = ""
    assert fe._is_own_post({"bot_id": "B_SELF", "user": "U_OTHER"}) is True
    assert fe._is_own_post({"bot_id": "B_OTHER", "user": "U_OTHER"}) is False


async def test_catch_up_drops_a_message_older_than_the_replay_window(caplog):
    fe = _frontend_with()
    old_ts = f"{time.time() - slack_mod.DEFAULT_MAX_AGE_SECONDS - 60:.6f}"
    fe._ingest_event = AsyncMock()
    await fe._ingest_missed(
        "C1", "", [{"ts": old_ts, "text": "stale order", "user": "U1"}]
    )
    fe._ingest_event.assert_not_awaited()
    assert f"C1/{old_ts} is older than the replay window" in _messages(caplog)


async def test_a_stored_failed_event_past_the_window_is_dropped_not_replayed(
    caplog, tmp_path, monkeypatch
):
    """The store filters by age itself, so the frontend's own check is the second
    guard for a store that hands back an old event (a restored or edited file)."""
    fe = _frontend_with()
    old_ts = f"{time.time() - slack_mod.DEFAULT_MAX_AGE_SECONDS - 60:.6f}"
    event = {"ts": old_ts, "channel": "C1", "text": "stale", "user": "U1"}
    store = MagicMock()
    store.pending.return_value = [event]
    monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path)
    fe._failed_events_cache = (tmp_path / "state" / "slack.failed_events.json", store)
    fe._ingest_event = AsyncMock()
    await fe._replay_failed_events()
    fe._ingest_event.assert_not_awaited()
    store.discard.assert_called_once_with("C1", old_ts)
    assert "older than the replay window" in _messages(caplog)


# --- attachments ---


async def test_a_cancelled_download_releases_its_inbox_placeholder(frontend, tmp_path):
    frontend._download_file = AsyncMock(side_effect=asyncio.CancelledError)
    files = [{"id": "F1", "name": "doc.pdf", "url_private_download": "https://x"}]
    with (
        patch.object(frontend, "_workspace_path", return_value=tmp_path),
        pytest.raises(asyncio.CancelledError),
    ):
        await frontend._save_files(42, files)
    assert not (tmp_path / "inbox" / "doc.pdf").exists()


async def test_a_full_inbox_skips_the_file_not_the_message(frontend, tmp_path, caplog):
    # Avery, 2026-12-21: a full inbox raised out of the listener, and 4 review
    # tasks were lost with their text. The file is skipped; the message stays.
    from claude_on_the_fly import agent

    frontend._download_file = AsyncMock()
    files = [
        {"id": "F1", "name": "payload.json", "url_private_download": "https://x"},
        {"id": "F2", "name": "b.png", "url_private_download": "https://y"},
    ]
    with (
        patch.object(frontend, "_workspace_path", return_value=tmp_path),
        patch.object(
            slack_mod,
            "inbox_path",
            side_effect=agent.InboxQuotaExceeded("inbox cap reached (9/9 files)"),
        ),
        caplog.at_level(logging.WARNING, logger="claude_on_the_fly.slack"),
    ):
        lines = await frontend._save_files(42, files)
    assert lines == [
        "[File not saved: payload.json (this conversation's inbox is full)]",
        "[File not saved: b.png (this conversation's inbox is full)]",
    ]
    frontend._download_file.assert_not_awaited()
    assert "inbox cap reached (9/9 files)" in _messages(caplog)


async def test_a_failed_download_marks_nothing_and_reports_no_file(frontend, tmp_path):
    frontend._download_file = AsyncMock(side_effect=RuntimeError("boom"))
    files = [{"id": "F1", "name": "doc.pdf", "url_private_download": "https://x"}]
    with patch.object(frontend, "_workspace_path", return_value=tmp_path):
        assert await frontend._save_files(42, files) == []
    assert not (tmp_path / "inbox" / "doc.pdf").exists()


async def test_a_taint_registry_failure_does_not_lose_the_download(
    tmp_path, monkeypatch, caplog
):
    class BrokenRegistry:
        def mark(self, *args, **kwargs):
            raise OSError("registry is read-only")

    monkeypatch.setattr(taint, "taint_mode", lambda: "enforce")
    monkeypatch.setattr(taint, "TaintRegistry", BrokenRegistry)
    dest = tmp_path / "doc.bin"
    mock_ctx, _session = _slack_tests.TestDownloadFile._mock_aiohttp(b"payload")
    with patch("claude_on_the_fly.slack.aiohttp.ClientSession", return_value=mock_ctx):
        await slack_mod.SlackFrontend._download_file(
            "https://files.slack.com/f", dest, "xoxp-tok"
        )
    assert dest.read_bytes() == b"payload"
    assert "could not mark attachment" in _messages(caplog)


async def test_an_endless_redirect_chain_is_refused_not_followed_forever(tmp_path):
    response = MagicMock()
    response.status = 302
    response.headers = {"Location": "https://cdn.example.com/next"}
    get_ctx = MagicMock()
    get_ctx.__aenter__ = AsyncMock(return_value=response)
    get_ctx.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=get_ctx)
    client_ctx = MagicMock()
    client_ctx.__aenter__ = AsyncMock(return_value=session)
    client_ctx.__aexit__ = AsyncMock(return_value=False)
    dest = tmp_path / "doc.bin"
    with (
        patch("claude_on_the_fly.slack.aiohttp.ClientSession", return_value=client_ctx),
        pytest.raises(ValueError, match="exceeded 5 redirects"),
    ):
        await slack_mod.SlackFrontend._download_file(
            "https://files.slack.com/f", dest, "xoxp-tok"
        )
    assert session.get.call_count == slack_mod.DOWNLOAD_MAX_REDIRECTS + 1
    assert not dest.exists()
    # The bearer token left with the first hop off Slack's hosts.
    assert session.get.call_args_list[-1].kwargs["headers"] == {}
