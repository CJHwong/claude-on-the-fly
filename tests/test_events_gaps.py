"""Gap test for EventLog: list and tuple values are masked element by element."""

from __future__ import annotations

import json
from pathlib import Path

from claude_on_the_fly.events import EventLog


def test_sequence_extras_are_sanitised_per_element(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    EventLog(path).append(
        "run",
        source="cron",
        identifier="nightly",
        steps=["clean\x07bell", ("nested\x07", 3), {"inner": ["deep\x07"]}],
        pair=("a", 1, None),
    )

    record = json.loads(path.read_text().strip())

    assert record["steps"] == ["cleanbell", ["nested", 3], {"inner": ["deep"]}]
    assert record["pair"] == ["a", 1, None]
