"""ProcessLedger: the refusal and failure branches around the pid ledger.

The ledger decides which pids a startup sweep may SIGKILL, so a malformed row
must be skipped rather than guessed at, and a symlinked ledger must be refused
rather than read through.
"""

from __future__ import annotations

import errno
import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest

from claude_on_the_fly.jobs import orphans
from claude_on_the_fly.jobs.orphans import ProcessLedger

LOGGER = "claude_on_the_fly.jobs.orphans"


def _ledger(tmp_path: Path) -> ProcessLedger:
    return ProcessLedger(tmp_path / "jobs" / "worker.pids")


def _track_descriptors(
    monkeypatch: pytest.MonkeyPatch, suffix: str
) -> tuple[list[int], list[int]]:
    """(opened, closed) descriptors for paths ending in `suffix`."""
    real_open, real_close = os.open, os.close
    opened: list[int] = []
    closed: list[int] = []

    def tracking_open(path: Any, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, *args, **kwargs)
        if str(path).endswith(suffix):
            opened.append(fd)
        return fd

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(orphans.os, "open", tracking_open)
    monkeypatch.setattr(orphans.os, "close", tracking_close)
    return opened, closed


def _refuse_fchmod(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError(errno.EPERM, "no chmod here")

    monkeypatch.setattr(orphans.os, "fchmod", refuse)


@pytest.mark.parametrize("pgid", [0, -7, True], ids=repr)
def test_record_refuses_an_invalid_pgid(
    tmp_path: Path, pgid: int, caplog: pytest.LogCaptureFixture
) -> None:
    """`True` parses as 1 in JSON and must never be recorded as pid 1."""
    ledger = _ledger(tmp_path)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ledger.record(pgid, "claude")
    assert "refusing to record invalid pgid" in caplog.text
    assert not ledger.path.exists()


def test_record_closes_its_descriptor_when_the_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = _ledger(tmp_path)
    opened, closed = _track_descriptors(monkeypatch, "worker.pids")
    _refuse_fchmod(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ledger.record(4242, "claude")  # must not raise
    assert "could not record process group 4242" in caplog.text
    assert len(opened) == 1 and opened[0] in closed  # no leaked descriptor


def test_a_symlinked_ledger_is_refused_not_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A planted link could aim the sweep's SIGKILL at pids it chose."""
    ledger = _ledger(tmp_path)
    ledger.path.parent.mkdir(parents=True)
    planted = tmp_path / "planted.pids"
    planted.write_text(json.dumps({"pgid": 4242, "command": "claude"}) + "\n")
    ledger.path.symlink_to(planted)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert ledger._records() == []
        assert ledger.sweep() == 0
    assert "refusing symlinked process ledger" in caplog.text
    assert "4242" in planted.read_text()  # target untouched


@pytest.mark.parametrize(
    "line",
    [
        "[1, 2]",
        "5",
        '{"pgid": 1, "command": "c", "start_time": 0}',
        '{"pgid": 1, "command": "c", "start_time": -3}',
        '{"pgid": 1, "command": "c", "start_time": true}',
        '{"pgid": 1, "command": "c", "start_time": "soon"}',
        '{"pgid": 1, "command": "c", "executable": 5}',
        '{"pgid": true, "command": "c"}',
        '{"pgid": 1, "command": ""}',
    ],
)
def test_a_row_of_the_wrong_shape_is_skipped(
    tmp_path: Path, line: str, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = _ledger(tmp_path)
    ledger.path.parent.mkdir(parents=True)
    good = {"pgid": 9, "command": "c", "start_time": 12.5, "executable": "/bin/c"}
    ledger.path.write_text(line + "\n" + json.dumps(good) + "\n")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        records = ledger._records()
    assert [(r.pgid, r.command) for r in records] == [(9, "c")]
    assert records[0].start_time == 12.5 and records[0].executable == "/bin/c"
    assert "skipping malformed ledger line" in caplog.text


def test_a_failed_rewrite_cleans_up_and_releases_its_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = _ledger(tmp_path)
    ledger.record(4242, "claude")
    before = ledger.path.read_text()
    opened, closed = _track_descriptors(monkeypatch, ".tmp")
    _refuse_fchmod(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ledger.forget(4242)  # must not raise
    assert "could not rewrite the process ledger" in caplog.text
    assert len(opened) == 1 and opened[0] in closed
    assert list(ledger.path.parent.glob("*.tmp")) == []
    assert ledger.path.read_text() == before  # the old ledger is intact
