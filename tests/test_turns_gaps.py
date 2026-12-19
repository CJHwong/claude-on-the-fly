"""TurnJournal bounds: an oversized journal is refused, an overfull one is cut.

The journal is rewritten whole on every mutation, so a flood of unanswered turns
or one giant paste must not grow it (or the rewrite) without limit. Dropping is
oldest-first and always logged: a dropped turn is a person whose message will
not replay.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from claude_on_the_fly import turns
from claude_on_the_fly.turns import PendingTurn, TurnJournal

LOGGER = "claude_on_the_fly.turns"


@pytest.fixture
def journal(tmp_path: Path) -> TurnJournal:
    return TurnJournal(tmp_path / "state" / "slack.turns.json")


def _turn(turn_id: str, text: str = "do the thing") -> PendingTurn:
    return PendingTurn(
        chat_id=7,
        text=text,
        route={"channel": "C1"},
        turn_id=turn_id,
        recorded_at=1000.0,
    )


def test_a_journal_over_the_read_cap_is_refused_and_left_in_place(
    journal: TurnJournal,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    journal.record(_turn("t1"))
    size = journal.path.stat().st_size
    monkeypatch.setattr(turns, "MAX_JOURNAL_READ_BYTES", size - 1)
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert journal.pending() == []
    assert "treating as empty" in caplog.text
    assert journal.path.stat().st_size == size  # kept for the operator to inspect
    monkeypatch.setattr(turns, "MAX_JOURNAL_READ_BYTES", size)
    assert [t.turn_id for t in journal.pending()] == ["t1"]


def test_a_journal_with_too_many_entries_keeps_the_newest(
    journal: TurnJournal,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(turns, "MAX_JOURNAL_ENTRIES", 3)
    journal.path.parent.mkdir(parents=True)
    rows = [
        _turn(f"t{n}").to_dict() for n in (5, 1, 4, 2, 3)
    ]  # on-disk order is not id order
    journal.path.write_text(json.dumps(rows))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        kept = journal.pending()
    assert sorted(t.turn_id for t in kept) == ["t3", "t4", "t5"]
    assert "keeping the newest" in caplog.text


def test_recording_past_the_entry_cap_drops_the_oldest(
    journal: TurnJournal,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(turns, "MAX_JOURNAL_ENTRIES", 2)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for n in (1, 2, 3):
            journal.record(_turn(f"t{n}"))
    assert sorted(t.turn_id for t in journal.pending()) == ["t2", "t3"]
    assert "dropping 1 oldest" in caplog.text


def test_recording_past_the_byte_cap_halves_the_journal_oldest_first(
    journal: TurnJournal,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = TurnJournal(journal.path.with_name("probe.json"))
    probe.record(_turn("t0", text="x" * 200))
    one_entry = probe.path.stat().st_size
    cap = int(one_entry * 3.5)  # three entries fit, four do not
    monkeypatch.setattr(turns, "MAX_JOURNAL_BYTES", cap)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for n in range(1, 7):
            journal.record(_turn(f"t{n}", text="x" * 200))
            assert journal.path.stat().st_size <= cap
    kept = sorted(t.turn_id for t in journal.pending())
    assert kept[-1] == "t6"  # the newest turn is never the one dropped
    assert kept == sorted(kept) and len(kept) <= 3
    assert "over" in caplog.text and "oldest" in caplog.text


def test_a_single_entry_over_the_byte_cap_is_not_journaled(
    journal: TurnJournal,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The turn still runs; it just cannot replay. The message is never truncated."""
    monkeypatch.setattr(turns, "MAX_JOURNAL_BYTES", 300)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        journal.record(_turn("t1", text="giant paste " * 100))
    assert journal.pending() == []
    assert "exceeds 300 bytes, not journaling" in caplog.text


def test_a_journal_removed_between_the_size_check_and_the_read_is_empty(
    journal: TurnJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size check and the read are two syscalls; a concurrent `forget` that
    deletes the last entry's file between them is an empty journal, not an error."""
    journal.record(_turn("t1"))
    real_read_text = Path.read_text

    def vanishing(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == journal.path:
            self.unlink()
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", vanishing)
    assert journal.pending() == []
