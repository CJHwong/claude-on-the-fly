"""First contact with an unlisted bot: one card, an approver's answer, a replay."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock

import pytest

from claude_on_the_fly import slack
from claude_on_the_fly import slack_bot_approvals as approvals
from claude_on_the_fly.slack import SlackFrontend
from tests.test_slack_parser import _make_frontend

ALERT = "C_ALERT"
CARD_TS = "1781239999.000100"
APPROVER = "U_BOSS"


@pytest.fixture(autouse=True)
def _alert_and_approver(monkeypatch):
    monkeypatch.setenv("SLACK_ALERT_TARGET", ALERT)
    monkeypatch.setenv("SLACK_APPROVERS", APPROVER)


def _post(
    text: str = "<@UBOT> please run the deploy", ts: float | None = None, **extra
):
    # A workflow-shaped post: a bot_message with no person behind it.
    event = {
        "type": "message",
        "subtype": "bot_message",
        "text": text,
        "bot_id": "B_FLOW",
        "bot_profile": {"id": "B_FLOW", "app_id": "A_FLOW", "name": "Deploy Flow"},
        "channel": "C07EBTHK6",
        "channel_type": "channel",
        "ts": f"{time.time() if ts is None else ts:.6f}",
    }
    event.update(extra)
    return event


def _frontend(**kwargs) -> SlackFrontend:
    fe = _make_frontend(**kwargs)
    fe._app.client.chat_postMessage = AsyncMock(  # type: ignore[invalid-assignment]
        return_value={"ok": True, "channel": ALERT, "ts": CARD_TS}
    )
    fe._app.client.chat_getPermalink = AsyncMock(  # type: ignore[invalid-assignment]
        return_value={"ok": True, "permalink": "https://example.slack.com/p1"}
    )
    fe._app.client.chat_update = AsyncMock()  # type: ignore[invalid-assignment]
    return fe


def _cards(fe: SlackFrontend) -> list:
    return fe._app.client.chat_postMessage.await_args_list  # type: ignore[union-attr]


def _nonce(fe: SlackFrontend) -> str:
    blocks = _cards(fe)[-1].kwargs["blocks"]
    actions = next(block for block in blocks if block["type"] == "actions")
    return actions["elements"][0]["value"]


def _click(nonce: str, action: str = approvals.ALLOW_ACTION_ID, **overrides) -> dict:
    body = {
        "actions": [{"action_id": action, "value": nonce}],
        "user": {"id": APPROVER},
        "channel": {"id": ALERT},
        "message": {"ts": CARD_TS},
    }
    body.update(overrides)
    return body


async def test_a_tagging_unlisted_bot_gets_one_card(caplog):
    fe = _frontend()
    with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
        await fe._ingest_event(_post())
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    assert "skipped: untrusted" in caplog.text
    # The card itself leaves a line, so the log shows the ask was made.
    assert "posted a first-contact card for bot B_FLOW" in caplog.text
    (card,) = _cards(fe)
    assert card.kwargs["channel"] == ALERT
    headline = card.kwargs["blocks"][0]["text"]
    assert headline["type"] == "plain_text"
    assert "Deploy Flow (B_FLOW, app A_FLOW)" in headline["text"]
    assert "Posted in <#C07EBTHK6>." in json.dumps(card.kwargs["blocks"])
    assert "https://example.slack.com/p1" in json.dumps(card.kwargs["blocks"])
    # The second post from the same bot finds the card still open.
    await fe._ingest_event(_post(ts=time.time() + 1))
    assert len(_cards(fe)) == 1


async def test_a_long_post_is_cut_in_the_card_and_says_so():
    fe = _frontend()
    await fe._ingest_event(_post(text="<@UBOT> " + "x" * 1000))
    excerpt = _cards(fe)[0].kwargs["blocks"][1]["text"]["text"]
    assert len(excerpt) == approvals.EXCERPT_CHARS + len(" [...]")
    assert excerpt.endswith(" [...]")


async def test_an_untagged_post_from_an_unlisted_bot_gets_no_card():
    fe = _frontend()
    await fe._ingest_event(_post(text="deploy finished"))
    assert _cards(fe) == []


async def test_no_alert_target_means_log_only(monkeypatch):
    monkeypatch.delenv("SLACK_ALERT_TARGET")
    fe = _frontend()
    await fe._ingest_event(_post())
    assert _cards(fe) == []


async def test_no_approver_means_no_card(monkeypatch, caplog):
    # A card nobody may press would only sit there.
    monkeypatch.setenv("SLACK_APPROVERS", "")
    fe = _frontend()
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await fe._ingest_event(_post())
    assert _cards(fe) == []
    assert "no approvers" in caplog.text


async def test_a_blocked_bot_gets_no_card():
    fe = _frontend(blocked_senders={"B_FLOW"})
    await fe._ingest_event(_post())
    assert _cards(fe) == []


async def test_a_silent_bot_gets_no_card():
    fe = _frontend(silent_sender_ids={"B_FLOW"})
    await fe._ingest_event(_post())
    assert _cards(fe) == []


async def test_a_failed_card_post_is_logged_and_retried_on_the_next_post(caplog):
    fe = _frontend()
    fe._app.client.chat_postMessage = AsyncMock(  # type: ignore[invalid-assignment]
        side_effect=RuntimeError("channel_not_found")
    )
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await fe._ingest_event(_post())
    assert "channel_not_found" in caplog.text
    assert fe._bot_card_by_bot == {}


async def test_allow_lets_tagged_posts_in_and_keeps_untagged_ones_out():
    fe = _frontend()
    trigger = _post()
    await fe._ingest_event(trigger)
    await fe._on_bot_card_action(_click(_nonce(fe)))
    # The post that raised the card is answered once, on the allow.
    fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
    assert fe._on_message.call_args.kwargs["source_event"].ts == trigger["ts"]  # type: ignore[union-attr]
    retired = fe._app.client.chat_update.await_args.kwargs  # type: ignore[union-attr]
    assert retired["ts"] == CARD_TS
    assert "allowed by <@U_BOSS> (only when it tags me," in retired["text"]
    assert "every channel" in retired["text"] and "no expiry" in retired["text"]
    assert "actions" not in json.dumps(retired["blocks"])
    fe._on_message.reset_mock()  # type: ignore[union-attr]
    await fe._ingest_event(_post(text="deploy finished", ts=time.time() + 2))
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    await fe._ingest_event(_post(ts=time.time() + 3))
    fe._on_message.assert_awaited_once()  # type: ignore[union-attr]


async def test_the_operators_drop_rule_still_applies_under_the_ceiling():
    fe = _frontend(
        bot_policies={
            "B_FLOW": {
                "mode": "selective",
                "drop_before_ai": [{"name": "deploys", "match": "please run"}],
            }
        }
    )
    await fe._ingest_event(_post())
    await fe._on_bot_card_action(_click(_nonce(fe)))
    # The replayed trigger meets the operator's rule and is dropped by it.
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]


async def test_blocked_senders_still_override_an_allow():
    fe = _frontend()
    await fe._ingest_event(_post())
    await fe._on_bot_card_action(_click(_nonce(fe)))
    fe._on_message.reset_mock()  # type: ignore[union-attr]
    blocked = _frontend(blocked_senders={"B_FLOW"})
    await blocked._ingest_event(_post(ts=time.time() + 5))
    blocked._on_message.assert_not_awaited()  # type: ignore[union-attr]


async def test_ignore_stops_further_cards_and_admits_nothing():
    fe = _frontend()
    await fe._ingest_event(_post())
    await fe._on_bot_card_action(_click(_nonce(fe), approvals.IGNORE_ACTION_ID))
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    retired = fe._app.client.chat_update.await_args.kwargs  # type: ignore[union-attr]
    assert "ignored by <@U_BOSS>" in retired["text"]
    await fe._ingest_event(_post(ts=time.time() + 4))
    assert len(_cards(fe)) == 1
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]


async def test_a_non_approver_click_is_ignored(caplog):
    fe = _frontend()
    await fe._ingest_event(_post())
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await fe._on_bot_card_action(_click(_nonce(fe), user={"id": "U_SOMEONE"}))
    assert "not an approver" in caplog.text
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    assert fe._bot_approvals.decision("B_FLOW") is None


@pytest.mark.parametrize(
    "where",
    [{"channel": {"id": "C_OTHER"}}, {"message": {"ts": "1.000001"}}],
    ids=["other-channel", "other-message"],
)
async def test_a_click_from_another_card_is_ignored(where, caplog):
    fe = _frontend()
    await fe._ingest_event(_post())
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await fe._on_bot_card_action(_click(_nonce(fe), **where))
    assert "for a card posted to" in caplog.text
    assert fe._bot_approvals.decision("B_FLOW") is None


async def test_an_unknown_or_spent_card_is_ignored():
    fe = _frontend()
    await fe._ingest_event(_post())
    nonce = _nonce(fe)
    await fe._on_bot_card_action(_click(nonce))
    await fe._on_bot_card_action(_click(nonce))
    # Answered once: the second click finds no open card and replays nothing.
    fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
    await fe._on_bot_card_action({"actions": []})
    await fe._on_bot_card_action(_click("nope"))
    fe._on_message.assert_awaited_once()  # type: ignore[union-attr]


async def test_a_click_from_a_silent_approver_is_dropped(monkeypatch):
    fe = _frontend(silent_sender_ids={APPROVER})
    await fe._ingest_event(_post())
    await fe._on_bot_card_action(_click(_nonce(fe)))
    assert fe._bot_approvals.decision("B_FLOW") is None


async def test_a_click_for_another_team_is_dropped():
    fe = _frontend()
    fe._team_id = "T_OURS"
    await fe._ingest_event(_post())
    await fe._on_bot_card_action(_click(_nonce(fe), team={"id": "T_OTHER"}))
    assert fe._bot_approvals.decision("B_FLOW") is None


async def test_a_trigger_older_than_a_day_is_not_replayed():
    fe = _frontend()
    await fe._ingest_event(_post(ts=time.time() - 25 * 3600))
    await fe._on_bot_card_action(_click(_nonce(fe)))
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    assert fe._bot_approvals.decision("B_FLOW") == approvals.ALLOW


async def test_a_trigger_already_answered_is_not_replayed():
    fe = _frontend()
    trigger = _post()
    await fe._ingest_event(trigger)
    fe._mark_processed(trigger["channel"], trigger["ts"])
    await fe._on_bot_card_action(_click(_nonce(fe)))
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]


async def test_a_failed_retire_does_not_undo_the_decision(caplog):
    fe = _frontend()
    fe._app.client.chat_update = AsyncMock(  # type: ignore[invalid-assignment]
        side_effect=slack.SlackApiError("message_not_found", {"ok": False})
    )
    await fe._ingest_event(_post())
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await fe._on_bot_card_action(_click(_nonce(fe)))
    assert "could not retire the bot card" in caplog.text
    assert fe._bot_approvals.decision("B_FLOW") == approvals.ALLOW


async def test_a_missing_permalink_leaves_the_card_without_a_link():
    fe = _frontend()
    fe._app.client.chat_getPermalink = AsyncMock(  # type: ignore[invalid-assignment]
        side_effect=slack.SlackApiError("not_found", {"ok": False})
    )
    await fe._ingest_event(_post())
    assert "Open the post" not in json.dumps(_cards(fe)[0].kwargs["blocks"])


async def test_decisions_survive_a_new_frontend():
    first = _frontend()
    await first._ingest_event(_post())
    await first._on_bot_card_action(_click(_nonce(first)))
    second = _frontend()
    assert "B_FLOW" in second._allowed_bot_ids
    await second._ingest_event(_post(ts=time.time() + 6))
    second._on_message.assert_awaited_once()  # type: ignore[union-attr]
    stored = json.loads(
        (slack.DATA_DIR / "state" / approvals.STATE_NAME).read_text(encoding="utf-8")
    )
    assert stored["B_FLOW"]["decision"] == "allow"
    assert stored["B_FLOW"]["by"] == APPROVER
    mode = (slack.DATA_DIR / "state" / approvals.STATE_NAME).stat().st_mode & 0o777
    assert mode == 0o600


# --- the state file on its own -------------------------------------------------


def _card() -> approvals.BotCard:
    return approvals.BotCard(
        bot_id="B1", app_id="", name="", channel="C1", event={"ts": "1.0"}
    )


def test_an_unreadable_or_odd_file_allows_nobody(tmp_path, caplog):
    path = tmp_path / approvals.STATE_NAME
    store = approvals.BotApprovals(path)
    assert store.allowed() == set()
    path.write_text("{not json")
    assert store.allowed() == set()
    path.write_text('["B1"]')
    assert store.allowed() == set()
    path.write_text(
        json.dumps(
            {
                "B1": {"decision": "allow"},
                "B2": {"decision": "maybe"},
                "B3": "allow",
                "B4": {"decision": "ignore"},
            }
        )
    )
    assert store.allowed() == {"B1"}
    assert store.decision("B4") == approvals.IGNORE
    assert store.decision("B2") is None
    assert "cannot read" in caplog.text and "not a JSON object" in caplog.text


def test_a_record_rewrites_the_file_and_is_read_back(tmp_path):
    store = approvals.BotApprovals(tmp_path / "state" / approvals.STATE_NAME)
    store.record(_card(), approvals.IGNORE, "U1")
    assert store.decision("B1") == approvals.IGNORE
    store.record(_card(), approvals.ALLOW, "U1")
    assert store.allowed() == {"B1"}
    assert not (tmp_path / "state" / (approvals.STATE_NAME + ".tmp")).exists()


def test_replay_freshness():
    now = 1_000_000.0
    assert approvals.replay_is_fresh({"ts": "999999.0"}, now)
    assert not approvals.replay_is_fresh({"ts": str(now - 25 * 3600)}, now)
    assert not approvals.replay_is_fresh({"ts": str(now + 60)}, now)
    assert not approvals.replay_is_fresh({"ts": "soon"}, now)
    assert not approvals.replay_is_fresh({}, now)
    assert approvals.replay_is_fresh({"ts": f"{time.time():.6f}"})


def test_a_card_for_an_unnamed_bot_without_an_app():
    card = _card()
    assert approvals.card_headline(card) == "Bot unnamed (B1) tagged me and was ignored"
    blocks = approvals.card_blocks(card, "", "", "n1")
    assert [block["type"] for block in blocks] == [
        "section",
        "section",
        "section",
        "context",
        "actions",
    ]
    assert blocks[1]["text"]["text"] == "(no text)"
    # The scope of the grant is on the card, not left to guess.
    assert "every channel" in blocks[2]["text"]["text"]
    assert blocks[3]["elements"][0]["text"] == "Posted in <#C1>."


def test_the_context_line_takes_only_slack_shaped_ids_and_links():
    card = approvals.BotCard(
        bot_id="B1", app_id="A1", name="x", channel="not a channel", event={}
    )
    assert approvals.card_context(card, "javascript:alert(1)") == ""
    assert approvals.card_context(card, "https://x.slack.com/p1|evil>") == ""
    blocks = approvals.card_blocks(card, "text", "", "n1")
    assert [block["type"] for block in blocks] == [
        "section",
        "section",
        "section",
        "actions",
    ]


# --- slack.unlisted_bots: ask (default) | allow | drop ----------------------


async def test_allow_mode_answers_an_unlisted_bot_that_tags_us(monkeypatch, caplog):
    monkeypatch.setenv("SLACK_UNLISTED_BOTS", "allow")
    fe = _frontend()
    with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
        await fe._ingest_event(_post())
    fe._on_message.assert_awaited_once()  # type: ignore[union-attr]
    _, text = fe._on_message.call_args.args  # type: ignore[union-attr]
    # The same mention-only policy an approved bot gets: the tag is stripped.
    assert "<@UBOT>" not in text and "please run the deploy" in text
    assert _cards(fe) == []
    assert "admitted unlisted bot B_FLOW" in caplog.text


async def test_allow_mode_still_ignores_an_untagged_bot_post(monkeypatch):
    monkeypatch.setenv("SLACK_UNLISTED_BOTS", "allow")
    fe = _frontend()
    await fe._ingest_event(_post(text="deploy finished"))
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    assert _cards(fe) == []


async def test_allow_mode_never_admits_a_blocked_bot(monkeypatch):
    monkeypatch.setenv("SLACK_UNLISTED_BOTS", "allow")
    fe = _frontend(blocked_senders={"B_FLOW"})
    await fe._ingest_event(_post())
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]


async def test_allow_mode_keeps_an_operator_policy(monkeypatch):
    # A listed bot with its own policy is the operator's choice, not the
    # unlisted-bot default.
    monkeypatch.setenv("SLACK_UNLISTED_BOTS", "allow")
    fe = _frontend(
        allowed_bot_ids={"B_FLOW"},
        bot_policies={"B_FLOW": {"mode": "selective", "process_if": []}},
    )
    await fe._ingest_event(_post())
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]


async def test_drop_mode_logs_the_tag_and_posts_no_card(monkeypatch, caplog):
    monkeypatch.setenv("SLACK_UNLISTED_BOTS", "drop")
    fe = _frontend()
    with caplog.at_level("INFO", logger="claude_on_the_fly.slack"):
        await fe._ingest_event(_post())
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    assert _cards(fe) == []
    assert "skipped: untrusted" in caplog.text


@pytest.mark.parametrize("value", ["ASK", " ask ", ""])
async def test_ask_is_the_default_and_reads_loosely(monkeypatch, value):
    monkeypatch.setenv("SLACK_UNLISTED_BOTS", value)
    fe = _frontend()
    await fe._ingest_event(_post())
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    assert len(_cards(fe)) == 1


async def test_an_unknown_value_asks_and_warns_once(monkeypatch, caplog):
    # A typo must not open the door: it falls back to the approval card.
    monkeypatch.setenv("SLACK_UNLISTED_BOTS", "alow")
    fe = _frontend()
    with caplog.at_level("WARNING", logger="claude_on_the_fly.slack"):
        await fe._ingest_event(_post())
        await fe._ingest_event(_post(text="<@UBOT> again", ts=time.time() + 1))
    fe._on_message.assert_not_awaited()  # type: ignore[union-attr]
    assert len(_cards(fe)) == 1
    assert caplog.text.count("slack.unlisted_bots") == 1
