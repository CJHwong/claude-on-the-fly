import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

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
        ("replayed", "manual"),
        ("compact", "manual"),
        ("journaled", "busy"),
        ("rootless", "missing"),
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
    if case == "replayed":
        src = replace(t.source_event, is_replayed=True)
        monkeypatch.setattr(journal, "parked", lambda: [replace(t, source_event=src)])
    if case == "compact":
        monkeypatch.setattr(journal, "parked", lambda: [replace(t, compact=True)])
    if case == "journaled":
        # Another turn for the same chat already waits in the live journal.
        journal.record(replace(t, turn_id="t2"))
    if case == "rootless":
        del msgs[0]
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


def realistic_notice(turn, domain="acme", query=True):
    """The text conversations.replies returns for #178's linked notice: Slack
    escapes `&` inside a link as `&amp;`."""
    link = f"https://{domain}.slack.com/archives/C1/p21"
    if query:
        link += "?thread_ts=1.1&amp;cid=C1"
    return recover.nudge_notice(turn.text) + f" <{link}|Original request>"


@pytest.mark.parametrize(
    "domain,query",
    [("acme", True), ("acme", False), ("acme-corp.enterprise", True)],
)
async def test_a_notice_as_slack_returns_it_is_recognised(
    scenario, tmp_path, domain, query
):
    front, turn, msgs = scenario
    msgs.append(
        {"user": "U3", "ts": "3.1", "text": realistic_notice(turn, domain, query)}
    )
    assert (await recover.evaluate(front, tmp_path, "t1", "")).startswith("ready ")


@pytest.mark.parametrize(
    "text",
    [
        # Another workspace's domain shape, a different message, a different
        # conversation, and an unescaped extra parameter.
        "https://acme.slack.com.evil.example/archives/C1/p21",
        "https://acme.slack.com/archives/C1/p22",
        "https://acme.slack.com/archives/C2/p21",
        "https://acme.slack.com/archives/C1/p21?thread_ts=1.1&amp;cid=C1&amp;x=1",
        "https://a.b.enterprise.slack.com/archives/C1/p21",
    ],
)
async def test_a_notice_linking_anything_else_is_later_activity(
    scenario, tmp_path, text
):
    front, turn, msgs = scenario
    msgs.append(
        {
            "user": "U3",
            "ts": "3.1",
            "text": recover.nudge_notice(turn.text) + f" <{text}|Original request>",
        }
    )
    assert (await recover.evaluate(front, tmp_path, "t1", "")).startswith("later")


async def test_a_request_older_than_the_daemon_is_expired(scenario, tmp_path):
    """A request written before this daemon started is stale even inside the
    30-second window: it was meant for a daemon that is gone."""
    front, _, _ = scenario
    root = tmp_path / "mailbox"
    root.mkdir()
    request = root / ("a" * 32 + ".request")
    request.write_text(json.dumps(["t1", "", recover.time.time() - 5]))
    task = asyncio.create_task(recover.serve(front, root))
    try:
        for _ in range(40):
            await asyncio.sleep(0.1)
            if request.with_suffix(".result").exists():
                break
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert request.with_suffix(".result").read_text() == "expired"


async def run_once(front, root, turn_id, stamp):
    root.mkdir(exist_ok=True)
    task = asyncio.create_task(recover.serve(front, root))
    await asyncio.sleep(0)
    request = root / (uuid4().hex + ".request")
    staged = request.with_suffix(".tmp")
    staged.write_text(json.dumps([turn_id, stamp, recover.time.time()]))
    staged.replace(request)
    try:
        for _ in range(60):
            await asyncio.sleep(0.1)
            if request.with_suffix(".result").exists():
                return request.with_suffix(".result").read_text()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    raise AssertionError("no result")


async def test_a_slow_dispatch_is_never_cut_off_after_the_journal_write(
    scenario, tmp_path, monkeypatch
):
    """Only the Slack read is bounded. Once the claim and the journal entry are
    written, the turn must reach the queue, however long the resumed notice
    takes, or the chat stays busy with a turn nothing runs."""
    front, _, _ = scenario
    owner = front._orchestrator
    stamp = (await recover.evaluate(front, tmp_path, "t1", ""))[6:]
    enqueued = []

    async def slow_replay(chat, entries):
        await asyncio.sleep(0.3)
        enqueued.extend(entries)

    owner._replay_chat = slow_replay
    real_wait_for = asyncio.wait_for
    monkeypatch.setattr(
        recover.asyncio, "wait_for", lambda aw, _t: real_wait_for(aw, 0.1)
    )
    result = await run_once(front, tmp_path / "mailbox", "t1", stamp)
    assert result == "queued"
    assert [e.turn_id for e in enqueued] == ["t1"]


async def test_a_slack_read_that_hangs_claims_nothing(scenario, tmp_path, monkeypatch):
    front, _, _ = scenario

    async def hang(**_):
        await asyncio.sleep(5)

    front._app.client.conversations_replies = hang
    monkeypatch.setattr(recover, "FETCH_TIMEOUT_S", 0.1, raising=False)
    result = await recover.evaluate(front, tmp_path, "t1", "")
    assert result == "source unavailable: retry"
    assert not list(tmp_path.glob("claim-*"))
    front._orchestrator._replay_chat.assert_not_awaited()


def test_list_marks_claimed_entries(scenario, tmp_path, monkeypatch, capsys):
    _, turn, _ = scenario
    state = tmp_path / "state"
    state.mkdir()
    journal = TurnJournal(state / "slack.turns.json")
    journal.park(turn)
    journal.park(replace(turn, turn_id="t2", source_event=None))
    monkeypatch.setattr(recover, "DATA_DIR", tmp_path)
    root = state / "slack-recovery"
    root.mkdir()
    (root / ("claim-" + recover.digest(["C1", "2.1"]))).touch()
    monkeypatch.setattr("sys.argv", ["cotf", "recover", "list"])
    recover.main()
    rows = {r["id"]: r for r in map(json.loads, capsys.readouterr().out.splitlines())}
    assert rows["t1"]["claimed"] is True
    assert rows["t2"]["claimed"] is False
