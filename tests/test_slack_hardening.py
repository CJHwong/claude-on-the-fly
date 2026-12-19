"""Fail-closed hardening: bot policy, channel kind, containment, approvers.

Each class pins one place that used to fail open:

- a malformed bot policy was ignored, restoring the unrestricted trusted-bot
  bypass the policy was written to narrow;
- a missing/unknown ``channel_type`` fell between the mention gate and the
  bot-DM check and was treated as a DM;
- the command broker's ``_contained`` treated an unresolvable path as
  contained;
- approval clicks were authorised by the trigger allowlist, so a ``*``
  allowlist let anyone who could see the card grant the agent a host.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_on_the_fly.commands import _contained
from claude_on_the_fly.slack import (
    SlackFrontend,
    _bot_policy_decision,
    _parse_bot_policy,
)


def _make_frontend(
    *,
    allowed_user_ids: set[str] | None = None,
    allowed_bot_ids: set[str] | None = None,
    blocked_senders: set[str] | None = None,
    bot_policies: dict[str, object] | None = None,
    approver_ids: set[str] | None = None,
    token: str = "xoxp-tok",
) -> SlackFrontend:
    with patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls:
        mock_app = MagicMock()
        mock_app.client = MagicMock()
        mock_app.client.chat_postMessage = AsyncMock(return_value={"ts": "99.0"})
        mock_app.client.chat_update = AsyncMock()
        mock_app.client.conversations_info = AsyncMock(
            side_effect=RuntimeError("no such conversation")
        )
        mock_app_cls.return_value = mock_app
        fe = SlackFrontend(
            "xapp-tok",
            token,
            "U_SELF",
            allowed_user_ids=allowed_user_ids,
            allowed_bot_ids=allowed_bot_ids,
            blocked_senders=blocked_senders,
            bot_policies=bot_policies,
            approver_ids=approver_ids,
        )
    fe._on_message = AsyncMock()
    # Short-circuit helpers that would hit the network, as the parser tests do.
    fe._resolve_sender = AsyncMock(return_value="someone")  # type: ignore[assignment]
    fe._resolve_session_metadata = AsyncMock()  # type: ignore[assignment]
    return fe


def _bot_event(**overrides) -> dict:
    event = {
        "type": "message",
        "subtype": "bot_message",
        "text": "deploy finished",
        "bot_id": "B_ALERT",
        "channel": "C1",
        "channel_type": "channel",
        "ts": "1781239423.701139",
    }
    event.update(overrides)
    return event


def _human_event(**overrides) -> dict:
    event = {
        "type": "message",
        "text": "hello",
        "user": "U_ALLOWED",
        "channel": "D1",
        "channel_type": "im",
        "ts": "1781239423.701139",
    }
    event.update(overrides)
    return event


# ---------------------------------------------------------------------------
# 1. Bot policy parse errors drop the bot's messages
# ---------------------------------------------------------------------------


class TestInvalidBotPolicyFailsClosed:
    @pytest.mark.parametrize(
        "raw",
        [
            "drop",  # not a mapping
            {"mode": "typo"},
            {"proces_if": []},  # misspelled key: the restriction must not vanish
            {"process_if": "x"},
            {"process_if": [{"name": "x", "match": "a("}]},
            {"process_if": [{"name": "x", "match": "y", "extra": 1}]},
            {"audit_dropped_events": "yes"},
        ],
    )
    def test_invalid_policy_parses_to_a_drop(self, raw, caplog):
        with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.slack"):
            policy = _parse_bot_policy("B_ALERT", raw)
        assert policy is not None
        assert _bot_policy_decision(policy, text="anything", user_id="U_SELF") == (
            False,
            "invalid_policy",
        )
        assert "invalid bot policy" in caplog.text

    def test_absent_policy_is_still_no_policy(self):
        assert _parse_bot_policy("B_ALERT", None) is None

    def test_valid_policy_is_unchanged(self):
        policy = _parse_bot_policy("B_ALERT", {"mode": "all"})
        assert policy is not None
        assert _bot_policy_decision(policy, text="anything", user_id="U_SELF") == (
            True,
            "mode_all",
        )

    async def test_trusted_bot_with_invalid_policy_is_dropped(self, caplog):
        fe = _make_frontend(
            allowed_bot_ids={"B_ALERT"},
            bot_policies={"B_ALERT": {"mode": "typo"}},
        )
        with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.slack"):
            await fe._ingest_event(_bot_event())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "invalid bot policy" in caplog.text

    async def test_trusted_bot_without_policy_still_dispatches(self):
        fe = _make_frontend(allowed_bot_ids={"B_ALERT"}, bot_policies={})
        await fe._ingest_event(_bot_event())
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]

    async def test_malformed_policy_table_drops_bot_messages(
        self, operator_settings, caplog
    ):
        operator_settings.write_text("slack:\n  bot_policies: []\n")
        fe = _make_frontend(allowed_bot_ids={"B_ALERT"})
        with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.slack"):
            await fe._ingest_event(_bot_event())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "invalid bot_policies" in caplog.text

    async def test_empty_policy_entry_drops_bot_messages(
        self, operator_settings, caplog
    ):
        operator_settings.write_text("slack:\n  bot_policies:\n    B_ALERT:\n")
        fe = _make_frontend(allowed_bot_ids={"B_ALERT"})
        with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.slack"):
            await fe._ingest_event(_bot_event())
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "invalid bot policy" in caplog.text


# ---------------------------------------------------------------------------
# 2. Missing/unknown channel_type is not a DM
# ---------------------------------------------------------------------------


class TestUnknownChannelTypeFailsClosed:
    async def test_missing_channel_type_unresolvable_is_dropped(self, caplog):
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"})
        event = _human_event()
        del event["channel_type"]
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.slack"):
            await fe._ingest_event(event)
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "unknown channel_type" in caplog.text

    async def test_unknown_channel_type_is_dropped_even_with_mention(self, caplog):
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"})
        event = _human_event(channel_type="weird", text="<@U_SELF> hello")
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.slack"):
            await fe._ingest_event(event)
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
        assert "unknown channel_type" in caplog.text

    async def test_missing_channel_type_resolved_as_dm_dispatches(self):
        """Catch-up history carries no channel_type; Slack can still name it."""
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"})
        fe._app.client.conversations_info = AsyncMock(
            return_value={"channel": {"is_im": True}}
        )
        event = _human_event()
        del event["channel_type"]
        await fe._ingest_event(event)
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]

    async def test_missing_channel_type_resolved_as_channel_needs_mention(self):
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"})
        fe._app.client.conversations_info = AsyncMock(
            return_value={"channel": {"name": "general"}}
        )
        event = _human_event(channel="C1")
        del event["channel_type"]
        await fe._ingest_event(event)
        fe._on_message.assert_not_awaited()  # type: ignore[union-attr]

        await fe._ingest_event(
            _human_event(
                channel="C1",
                channel_type="channel",
                text="<@U_SELF> hello",
                ts="1781239424.701139",
            )
        )
        fe._on_message.assert_awaited_once()  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# 3. Command broker containment errors refuse
# ---------------------------------------------------------------------------


class TestContainedFailsClosed:
    def test_inside_and_outside_still_read_correctly(self, tmp_path):
        assert _contained(tmp_path, "sub/file.txt") is True
        assert _contained(tmp_path, "../escape.txt") is False

    def test_unresolvable_candidate_is_refused(self, tmp_path, monkeypatch, caplog):
        def boom(self, strict=False):
            raise OSError("symlink loop")

        monkeypatch.setattr(Path, "resolve", boom)
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.commands"):
            assert _contained(tmp_path, "link/file.txt") is False
        assert "refusing unresolvable path" in caplog.text


# ---------------------------------------------------------------------------
# 4. Approvers are separate from allowed senders
# ---------------------------------------------------------------------------


async def _click(fe: SlackFrontend, user_id: str, *, grant: bool = True):
    """One approval-button click against a fresh pending nonce."""
    future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    fe._pending_approvals["nonce"] = future
    await fe._on_approval_action(
        {
            "user": {"id": user_id},
            "actions": [
                {
                    "action_id": "cotf-grant" if grant else "cotf-deny",
                    "value": "nonce",
                }
            ],
        }
    )
    return future


class TestApproversSeparateFromTriggers:
    async def test_named_allowlist_approves_by_default(self, operator_settings):
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"})
        assert (await _click(fe, "U_ALLOWED")).result() is True
        assert not (await _click(fe, "U_STRANGER")).done()

    async def test_explicit_approvers_replace_the_default(self, operator_settings):
        operator_settings.write_text("slack:\n  approvers: [U_OTHER]\n")
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED", "U_OTHER"})
        # An allowed sender who is not a named approver cannot grant.
        assert not (await _click(fe, "U_ALLOWED")).done()
        assert (await _click(fe, "U_OTHER")).result() is True

    async def test_approver_need_not_be_a_trigger(self, operator_settings):
        operator_settings.write_text("slack:\n  approvers: [U_OP]\n")
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"})
        assert fe._is_allowed("U_OP") is False
        assert (await _click(fe, "U_OP")).result() is True

    async def test_wildcard_allowlist_approves_nobody_by_default(
        self, operator_settings, caplog
    ):
        fe = _make_frontend(allowed_user_ids={"*"})
        assert fe._is_allowed("U_RANDOM") is True  # trigger rights stay wide
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.slack"):
            assert not (await _click(fe, "U_RANDOM")).done()
        assert "slack.approvers" in caplog.text

    async def test_wildcard_allowlist_with_named_approvers(self, operator_settings):
        operator_settings.write_text("slack:\n  approvers: [U_OP]\n")
        fe = _make_frontend(allowed_user_ids={"*"})
        assert not (await _click(fe, "U_RANDOM")).done()
        assert (await _click(fe, "U_OP")).result() is True

    @pytest.mark.parametrize(
        "yaml", ["slack:\n  approvers: U_OP\n", "slack:\n  approvers: ['*']\n"]
    )
    async def test_malformed_approvers_approve_nobody(
        self, operator_settings, caplog, yaml
    ):
        operator_settings.write_text(yaml)
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"})
        with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.slack"):
            assert not (await _click(fe, "U_ALLOWED")).done()
        assert "invalid slack.approvers" in caplog.text

    async def test_empty_approvers_means_nobody(self, operator_settings):
        operator_settings.write_text("slack:\n  approvers: []\n")
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"})
        assert not (await _click(fe, "U_ALLOWED")).done()

    async def test_blocked_approver_cannot_grant(self, operator_settings):
        operator_settings.write_text("slack:\n  approvers: [U_OP]\n")
        fe = _make_frontend(allowed_user_ids={"U_ALLOWED"}, blocked_senders={"U_OP"})
        assert not (await _click(fe, "U_OP")).done()

    async def test_bot_token_own_id_is_not_a_default_approver(self, operator_settings):
        fe = _make_frontend(allowed_user_ids=set(), token="xoxb-tok")
        assert fe._approver_ids() == set()

    async def test_no_approvers_denies_without_posting_a_card(
        self, operator_settings, caplog
    ):
        from claude_on_the_fly.approvals import ApprovalRequest

        fe = _make_frontend(allowed_user_ids={"*"}, token="xoxb-tok")
        fe._sessions[1] = ("C1", "1781239423.701139")
        request = ApprovalRequest(
            kind="host", subject="pypi.org:443", detail="agent asked"
        )
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.slack"):
            assert await fe.ask_approval(request, chat_id=1) is False
        fe._app.client.chat_postMessage.assert_not_awaited()
        assert "no approvers configured" in caplog.text
