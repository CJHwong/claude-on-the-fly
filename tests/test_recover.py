import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from claude_on_the_fly import recover
from claude_on_the_fly.slack import _session_key
from claude_on_the_fly.source_event import SourceEvent
from claude_on_the_fly.turns import PendingTurn, TurnJournal


@pytest.fixture
def scenario(tmp_path):
    journal = TurnJournal(tmp_path / "slack.turns.json")
    source = SourceEvent("slack", "C1", "2.1", "1.1", "help", user="U1")
    turn = PendingTurn(
        _session_key("C1", "1.1"),
        "saved prompt",
        {"channel": "C1", "thread_ts": "1.1", "message_ts": "2.1"},
        turn_id="t1",
        source_event=source,
    )
    journal.park(turn)
    messages = [
        {"ts": "1.1", "user": "U2"},
        {"ts": "2.1", "user": "U1", "text": "help"},
    ]
    client = SimpleNamespace(
        conversations_replies=AsyncMock(return_value={"messages": messages})
    )
    front = SimpleNamespace(
        _app=SimpleNamespace(client=client),
        _user_id="U3",
        _silent_sender_ids=set(),
        _is_allowed=lambda u: u == "U1",
    )
    owner = SimpleNamespace(
        _journal=journal,
        is_busy=lambda _: False,
        queue_size=lambda _: 0,
        _session_counters={},
        _replay_chat=AsyncMock(),
    )
    front._orchestrator = owner
    return front, turn, messages


async def test_once(scenario, tmp_path):
    front, turn, messages = scenario
    messages.append(
        {
            "user": "U3",
            "ts": "3.1",
            "text": recover.nudge_notice(turn.text)
            + " <https://example.slack.com/archives/C1/p21?thread_ts=1.1&cid=C1|Original request>",
        }
    )
    stamp = await recover.evaluate(front, tmp_path, "t1", "")
    assert stamp.startswith("ready ")
    assert not front._orchestrator._journal.pending()
    assert await recover.evaluate(front, tmp_path, "t1", stamp[6:]) == "queued"
    resumed = front._orchestrator._journal.pending()[0]
    assert (
        resumed.text == turn.text
        and resumed.route == turn.route
        and resumed.replays > 0
    )
    front._orchestrator._replay_chat.assert_awaited_once_with(turn.chat_id, [resumed])
    assert await recover.evaluate(front, tmp_path, "t1", stamp[6:]) == "claimed"


@pytest.mark.parametrize(
    "case,reason",
    [
        ("changed", "changed"),
        ("identity", "changed"),
        ("edit", "changed"),
        ("reply", "later"),
        ("cancel", "later"),
        ("missing", "missing"),
        ("partial", "incomplete"),
        ("deny", "sender"),
        ("busy", "busy"),
        ("session", "busy"),
        ("preview", "preview"),
        ("source", "manual"),
        ("duplicate", "unknown"),
        ("offline", "offline"),
        ("write", "journal failed"),
    ],
)
async def test_deny(case, reason, scenario, tmp_path, monkeypatch):
    f, t, msgs = scenario
    owner = f._orchestrator
    journal = owner._journal
    if case == "changed":
        msgs[-1]["text"] = "different"
    if case == "identity":
        msgs[-1]["user"] = "U2"
    if case == "edit":
        msgs[-1]["edited"] = {"ts": "4"}
    if case in {"reply", "cancel"}:
        msgs.append(
            {"user": "U3" if case == "reply" else "U1", "ts": "4", "text": "stop"}
        )
    if case == "missing":
        msgs.clear()
    if case == "partial":
        f._app.client.conversations_replies.return_value["has_more"] = True
    if case == "deny":
        f._is_allowed = lambda u: False
    if case == "busy":
        owner.is_busy = lambda c: True
    if case == "session":
        owner._session_counters[t.chat_id] = "other"
    if case == "source":
        monkeypatch.setattr(journal, "parked", lambda: [replace(t, source_event=None)])
    if case == "duplicate":
        monkeypatch.setattr(journal, "parked", lambda: [t, t])
    if case == "offline":
        f._orchestrator = None
    if case == "write":
        monkeypatch.setattr(journal, "record", lambda _: None)
    stamp = await recover.evaluate(f, tmp_path, "t1", "")
    result = await recover.evaluate(
        f, tmp_path, "t1", "stale" if case == "preview" else stamp[6:]
    )
    assert result.startswith(reason)
    owner._replay_chat.assert_not_awaited()


async def test_bot(scenario, tmp_path, monkeypatch):
    f, t, msgs = scenario
    src = replace(t.source_event, bot_id="B1", subtype="bot_message")
    msgs[-1].update(bot_id="B1", subtype="bot_message")
    monkeypatch.setattr(
        f._orchestrator._journal, "parked", lambda: [replace(t, source_event=src)]
    )
    f._allowed_bot_ids = set()
    f._blocked_senders = set()
    f._bot_policy = lambda _: True
    assert await recover.evaluate(f, tmp_path, "t1", "") == "sender denied"
    f._allowed_bot_ids.add("B1")
    monkeypatch.setattr(
        "claude_on_the_fly.slack._bot_policy_decision", lambda *a, **kw: (False, "drop")
    )
    assert await recover.evaluate(f, tmp_path, "t1", "") == "bot policy denied"


async def test_service(scenario, tmp_path, monkeypatch, capsys):
    f, t, _ = scenario
    state = tmp_path / "state"
    state.mkdir()
    journal = TurnJournal(state / "slack.turns.json")
    journal.park(t)
    f._orchestrator._journal = journal
    monkeypatch.setattr(recover, "DATA_DIR", tmp_path)

    def cli(*args):
        monkeypatch.setattr("sys.argv", ["cotf", "recover", *args])
        recover.main()
        return capsys.readouterr().out

    assert "t1" in cli("list")
    root = state / "slack-recovery"
    root.mkdir()
    (root / "bad.request").touch()
    (root / ("b" * 32 + ".request")).write_text("invalid")
    (root / ("c" * 32 + ".request")).write_text('["old","",0]')
    (root / ("d" * 32 + ".request")).mkdir()
    task = asyncio.create_task(recover.serve(f, root))
    await asyncio.sleep(0)
    try:
        preview = await asyncio.to_thread(cli, "preview", "t1")
        assert "queued" in await asyncio.to_thread(
            cli, "run", "t1", "--confirm", preview.split()[1]
        )
        with pytest.raises(SystemExit):
            await asyncio.to_thread(cli, "run", "t1", "--confirm", preview.split()[1])
        assert (root / ("b" * 32 + ".result")).read_text().startswith("unverified")
        assert (root / ("c" * 32 + ".result")).read_text() == "expired"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    monkeypatch.setattr(recover.time, "sleep", lambda _: None)
    with pytest.raises(SystemExit, match="No receipt"):
        cli("preview", "t1")


@pytest.mark.parametrize("mode", ["human", "bot", "journal"])
async def test_silence_rechecked_before_claim(scenario, tmp_path, mode, monkeypatch):
    front, turn, msgs = scenario
    if mode == "bot":
        src = replace(turn.source_event, bot_id="B1")
        turn = replace(turn, source_event=src)
        msgs[-1]["bot_id"] = "B1"
        front._allowed_bot_ids = {"B1"}
        front._blocked_senders = set()
        front._bot_policy = lambda _: None
    monkeypatch.setattr(front._orchestrator._journal, "parked", lambda: [turn])
    preview = await recover.evaluate(front, tmp_path, "t1", "")
    assert preview.startswith("ready ")
    if mode == "journal":
        turn.route["suppress_reply"] = True
    else:
        front._silent_sender_ids.add("B1" if mode == "bot" else "U1")
    assert (await recover.evaluate(front, tmp_path, "t1", preview[6:])).startswith(
        "silent"
    )
    front._orchestrator._replay_chat.assert_not_awaited()
    assert not list(tmp_path.glob("claim-*"))


async def test_wrong_notice_link_blocks_recovery(scenario, tmp_path):
    front, turn, msgs = scenario
    msgs.append(
        {
            "ts": "3.1",
            "user": "U3",
            "text": recover.nudge_notice(turn.text)
            + " <https://example.slack.com/archives/C1/p22|Original request>",
        }
    )
    assert (await recover.evaluate(front, tmp_path, "t1", "")).startswith("later")


@pytest.mark.parametrize("kind", ["generic", "linked", "edited", "other", "file"])
async def test_fixed_notice_needs_an_unmodified_source_link(
    scenario, tmp_path, monkeypatch, kind
):
    front, _, msgs = scenario
    monkeypatch.setattr(recover, "nudge_notice", lambda _: "Stopped retrying.")
    notice = {"user": "U3", "ts": "3.1", "text": "Stopped retrying."}
    if kind != "generic":
        notice["text"] += (
            " <https://example.slack.com/archives/C1/p21|Original request>"
        )
    if kind == "edited":
        notice["edited"] = {"ts": "4.0"}
    if kind == "other":
        notice["user"] = "U2"
    if kind == "file":
        notice["files"] = [{"id": "F1"}]
    msgs.append(notice)
    result = await recover.evaluate(front, tmp_path, "t1", "")
    assert result.startswith("ready " if kind == "linked" else "later activity")
    front._orchestrator._replay_chat.assert_not_awaited()
