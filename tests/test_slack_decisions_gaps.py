"""Gap tests for slack_decisions: every refusal path must fail closed."""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from claude_on_the_fly import agent
from claude_on_the_fly import slack_decisions as sd

LABEL = "Publish the draft"
SPEC = {"action": LABEL, "target": "meeting thread", "details": "draft v1"}


def blocks_for(*labels: str, block_id: str = "b1") -> list[dict]:
    return [
        {
            "type": "actions",
            "block_id": block_id,
            "elements": [
                {"action_id": f"cotf-sugg:{i}", "text": {"text": label}}
                for i, label in enumerate(labels)
            ],
        }
    ]


def register(state, *, blocks=None, prompt="Please confirm."):
    return sd.register(
        state, "U_BOT", "C1", "100", "101", blocks or blocks_for(LABEL), prompt
    )


def args(mode="status", **overrides):
    values = dict(
        user="U1",
        channel="C1",
        thread="100",
        menu="101",
        label=LABEL,
        mode=mode,
        evidence=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


# --- register ---


def test_register_refuses_a_menu_without_exactly_one_actions_block(tmp_path):
    assert register(tmp_path, blocks=[{"type": "section"}]) is False
    two = blocks_for(LABEL) + blocks_for("Other", block_id="b2")
    assert register(tmp_path, blocks=two) is False
    assert not (tmp_path / sd.DB).exists()


def test_register_refuses_an_empty_prompt(tmp_path):
    assert register(tmp_path, prompt="   ") is False
    assert not (tmp_path / sd.DB).exists()


def test_register_refuses_empty_or_ambiguous_options(tmp_path):
    assert register(tmp_path, blocks=blocks_for()) is False
    assert register(tmp_path, blocks=blocks_for("Same", "Same")) is False
    assert not (tmp_path / sd.DB).exists()


@pytest.mark.parametrize(
    "prompt",
    [
        f"Approval: nobody\n{LABEL}\nmeeting thread\ndraft v1",
        f"Approval: <@U1>\n{LABEL}\nmeeting thread",
        "Approval: <@U1>\nWrong label\nmeeting thread\ndraft v1",
    ],
    ids=["no-user", "wrong-line-count", "label-mismatch"],
)
def test_register_refuses_a_malformed_bound_proposal(tmp_path, prompt):
    assert register(tmp_path, prompt=prompt) is False
    assert not (tmp_path / sd.DB).exists()


def test_register_refuses_a_bound_proposal_with_several_options(tmp_path):
    prompt = f"Approval: <@U1>\n{LABEL}\nmeeting thread\ndraft v1"
    assert register(tmp_path, blocks=blocks_for(LABEL, "Other"), prompt=prompt) is False


def test_register_fails_closed_when_the_database_cannot_open(tmp_path, caplog):
    missing = tmp_path / "no-such-dir"
    with caplog.at_level(logging.ERROR, logger=sd.LOG.name):
        assert register(missing) is False
    assert "No new grant issued" in caplog.text


def test_register_refuses_to_register_the_same_menu_twice(tmp_path):
    assert register(tmp_path) is True
    assert register(tmp_path) is False


# --- matches / active_turn / start ---


def test_matches_needs_exactly_one_ledger_row():
    now = datetime.now(UTC)
    call = (
        "U1", "C1", "100", "101", LABEL, now, now, b"bot", b"block", "cotf-sugg:0"
    )  # fmt: skip
    assert sd.matches([], *call) is False
    row = {"channel": "C1", "message_ts": "101"}
    assert sd.matches([row, dict(row)], *call) is False


def _turn(**overrides):
    turn = dict(
        phase="dispatched",
        compact=False,
        replays=0,
        source_event=None,
        turn_id="1700000000300000000-abcd1234",
        recorded_at=1700000030,
        text='[from-id: U1] [display: "test"] ' + LABEL,
        route=dict(
            channel="C1",
            thread_ts="100",
            message_ts="101",
            workspace=dict(name="ws"),
        ),
    )
    turn.update(overrides)
    return turn


PRESS = dict(
    channel="C1",
    thread_ts="100",
    message_ts="101",
    user_id="U1",
    display="test",
    label=LABEL,
    action_ts="1700000000.1",
    recorded_at="2023-11-14T22:13:20.200000+00:00",
)
NOW = datetime.fromtimestamp(1700000100, UTC)


def test_active_turn_accepts_the_one_matching_dispatched_turn():
    assert sd.active_turn([_turn()], PRESS, "ws", NOW) == _turn()["turn_id"]


def test_active_turn_refuses_zero_or_several_candidates():
    assert sd.active_turn([], PRESS, "ws", NOW) is None
    assert sd.active_turn([_turn(), _turn()], PRESS, "ws", NOW) is None
    assert sd.active_turn([_turn(phase="queued")], PRESS, "ws", NOW) is None


def test_active_turn_refuses_a_turn_accepted_long_after_the_press():
    late = _turn(turn_id="1700000600000000000-abcd1234", recorded_at=1700000610)
    assert sd.active_turn([late], PRESS, "ws", NOW) is None


def test_active_turn_refuses_a_turn_recorded_in_the_future():
    future = _turn(recorded_at=1700009999)
    assert sd.active_turn([future], PRESS, "ws", NOW) is None


@pytest.mark.parametrize(
    "marker",
    [
        {"v": 2},
        {"v": 1, "ledger": "other.jsonl", "pid": 5, "process_started_at": "t"},
        {
            "v": 1,
            "ledger": sd.bridge.LEDGER_NAME,
            "pid": True,
            "process_started_at": "t",
        },
        {"v": 1, "ledger": sd.bridge.LEDGER_NAME, "pid": 0, "process_started_at": "t"},
        {"v": 1, "ledger": sd.bridge.LEDGER_NAME, "pid": 5, "process_started_at": "t"},
    ],
    ids=["version", "ledger", "bool-pid", "zero-pid", "wrong-start-time"],
)
def test_start_refuses_a_marker_that_does_not_name_the_running_bridge(
    tmp_path, monkeypatch, marker
):
    marker = {"written_at": "1970-01-01T00:00:01+00:00", **marker}
    (tmp_path / sd.bridge.MARKER_NAME).write_text(json.dumps(marker))
    monkeypatch.setattr(sd.bridge, "process_started_at", lambda pid: "other-start")
    # The marker is judged before the database is touched.
    assert (
        sd.start(None, tmp_path, "ws", args(), b"m", b"k", b"bot", b"block", "a")
        is False
    )


# --- decide ---


@pytest.mark.parametrize(
    "spec",
    [
        None,
        "text",
        [],
        {"action": LABEL, "target": "t"},
        {**SPEC, "extra": "x"},
    ],
    ids=["none", "str", "list", "missing-key", "extra-key"],
)
def test_decide_refuses_a_spec_with_the_wrong_shape(tmp_path, spec):
    assert sd.decide(tmp_path, "ws", args(), spec) is None


@pytest.mark.parametrize(
    "spec",
    [
        {**SPEC, "action": "Another action"},
        {**SPEC, "target": ""},
        {**SPEC, "details": 7},
    ],
    ids=["action-differs-from-label", "empty-target", "non-string-details"],
)
def test_decide_refuses_a_spec_that_does_not_name_the_pressed_label(tmp_path, spec):
    assert sd.decide(tmp_path, "ws", args(), spec) is None


@pytest.mark.parametrize(
    "mode, evidence",
    [
        ("completed", "verified"),  # pending cannot jump to completed
        ("interrupted", "stopped"),  # pending cannot be interrupted
        ("corrected", "typo"),  # nothing completed to correct
        ("withdrawn", None),  # a withdrawal needs evidence
        ("withdrawn", "   "),
    ],
)
def test_decide_refuses_an_outcome_the_status_does_not_allow(tmp_path, mode, evidence):
    assert register(tmp_path) is True
    assert sd.decide(tmp_path, "ws", args(mode, evidence=evidence), SPEC) is None
    assert sd.decide(tmp_path, "ws", args("status"), SPEC) == "pending"


def test_decide_accepts_a_withdrawal_with_evidence_once(tmp_path):
    assert register(tmp_path) is True
    withdraw = args("withdrawn", evidence="operator changed their mind")
    assert sd.decide(tmp_path, "ws", withdraw, SPEC) == "withdrawn"
    assert sd.decide(tmp_path, "ws", args("status"), SPEC) == "withdrawn"
    # Same outcome and same evidence cannot be recorded twice.
    assert sd.decide(tmp_path, "ws", withdraw, SPEC) is None


# --- main ---


@pytest.fixture
def cli(tmp_path, monkeypatch):
    data = tmp_path / "data"
    state = data / "state"
    workspace = data / "workspaces" / "slack" / "chan"
    state.mkdir(parents=True)
    workspace.mkdir(parents=True)
    monkeypatch.setattr(agent, "DATA_DIR", data)
    monkeypatch.chdir(workspace)

    def run(mode, spec=SPEC, label=LABEL):
        argv = ["cotf-slack-decide", mode, "U1", "C1", "100", "101", label]
        monkeypatch.setattr("sys.argv", argv)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(spec)))
        return sd.main()

    return state, run


def test_main_prints_the_status_and_exits_zero(cli, capsys):
    state, run = cli
    assert register(state) is True
    assert run("status") == 0
    assert capsys.readouterr().out == "pending\n"


def test_main_prints_unverified_and_exits_one_for_an_unknown_menu(cli, capsys):
    state, run = cli
    assert register(state) is True
    assert run("status", label="Not an option") == 1
    assert capsys.readouterr().out == "unverified\n"


def test_main_fails_closed_when_the_database_is_missing(cli, capsys):
    _state, run = cli
    assert run("status") == 1
    assert capsys.readouterr().out == "unverified\n"


def test_main_fails_closed_outside_the_slack_workspace_tree(cli, capsys, monkeypatch):
    state, run = cli
    assert register(state) is True
    monkeypatch.chdir(state)
    assert run("status") == 1
    assert capsys.readouterr().out == "unverified\n"


def test_main_fails_closed_on_malformed_stdin(cli, capsys, monkeypatch):
    state, _run = cli
    assert register(state) is True
    monkeypatch.setattr("sys.argv", ["x", "status", "U1", "C1", "100", "101", LABEL])
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert sd.main() == 1
    assert capsys.readouterr().out == "unverified\n"
