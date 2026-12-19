"""KeyStateStore: junk on disk, and the prune and save failure branches.

Key files live where an agent-adjacent process can touch them, so a record is
read defensively (junk reads as zero, never as a huge count) and retention
re-verifies a file's identity before it unlinks.
"""

from __future__ import annotations

import errno
import logging
import os
import time
from pathlib import Path
from typing import Any

import pytest

from claude_on_the_fly.jobs import key_state
from claude_on_the_fly.jobs.key_state import KeyState, KeyStateStore

LOGGER = "claude_on_the_fly.jobs.key_state"


def _aged_key(store: KeyStateStore, name: str, age_s: float = 1000.0) -> Path:
    store.dir.mkdir(parents=True, exist_ok=True)
    path = store.dir / name
    path.write_text("{}")
    stamp = time.time() - age_s
    os.utime(path, (stamp, stamp))
    return path


@pytest.mark.parametrize("junk", [True, False, "7", 3.5, None, [], {"n": 1}], ids=repr)
def test_a_counter_that_is_not_an_integer_reads_as_zero(junk: Any) -> None:
    state = KeyState.from_dict(
        {"fires_since_change": junk, "failures": junk, "total_fires": junk}
    )
    assert (state.fires_since_change, state.failures, state.total_fires) == (0, 0, 0)


def test_a_counter_is_clamped_into_a_sane_range() -> None:
    state = KeyState.from_dict({"failures": -4, "total_fires": 10**12})
    assert state.failures == 0
    assert state.total_fires == 1_000_000


@pytest.mark.parametrize(
    "junk",
    [True, "12.5", None, float("nan"), float("inf"), float("-inf")],
    ids=repr,
)
def test_a_timestamp_that_is_not_a_finite_number_reads_as_zero(junk: Any) -> None:
    state = KeyState.from_dict({"last_failed_at": junk, "window_started_at": junk})
    assert (state.last_failed_at, state.window_started_at) == (0.0, 0.0)


def test_a_finite_timestamp_survives() -> None:
    state = KeyState.from_dict({"last_failed_at": 12, "window_started_at": 3.5})
    assert (state.last_failed_at, state.window_started_at) == (12.0, 3.5)


def test_a_failing_startup_prune_does_not_stop_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(self: KeyStateStore, **_kwargs: Any) -> list[Path]:
        raise PermissionError(errno.EACCES, "no")

    monkeypatch.setattr(KeyStateStore, "prune", refuse)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        store = KeyStateStore(tmp_path)
    assert "key-state prune failed" in caplog.text
    store.save("entry/item", KeyState(failures=2))  # still usable
    assert store.load("entry/item").failures == 2


def test_prune_skips_a_file_it_cannot_stat_at_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KeyStateStore(tmp_path)
    unreadable = _aged_key(store, "a__x.json")
    stale = _aged_key(store, "b__x.json")
    real_lstat = Path.lstat

    def lstat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == unreadable:
            raise OSError(errno.EIO, "io")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert store.prune(max_age_s=10.0) == [stale]
    assert unreadable.exists()


def test_prune_keeps_a_file_whose_stat_fails_before_the_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KeyStateStore(tmp_path)
    stale = _aged_key(store, "a__x.json")
    real_lstat = Path.lstat
    calls = {"n": 0}

    def lstat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == stale:
            calls["n"] += 1
            if calls["n"] > 1:
                raise OSError(errno.EIO, "io")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert store.prune(max_age_s=10.0) == []
    assert stale.exists()


def test_prune_never_deletes_a_key_refreshed_since_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fire that lands between the scan and the unlink makes the key live: the
    file was replaced under the same name, so it is not the stale one judged."""
    store = KeyStateStore(tmp_path)
    stale = _aged_key(store, "a__x.json")
    successor = store.dir / "successor.tmp"
    successor.write_text('{"fresh": true}')
    real_lstat = Path.lstat
    calls = {"n": 0}

    def lstat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == stale:
            calls["n"] += 1
            if calls["n"] == 2:
                os.replace(successor, stale)
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert store.prune(max_age_s=10.0) == []
    assert stale.read_text() == '{"fresh": true}'


def test_prune_reports_only_what_it_actually_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KeyStateStore(tmp_path)
    stuck = _aged_key(store, "a__x.json", age_s=2000)
    gone = _aged_key(store, "b__x.json", age_s=1000)
    real_unlink = Path.unlink

    def unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == stuck:
            raise PermissionError(errno.EACCES, "no")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert store.prune(max_age_s=10.0) == [gone]
    assert stuck.exists() and not gone.exists()


def test_a_failed_save_leaves_neither_a_temp_file_nor_a_half_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KeyStateStore(tmp_path)

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(key_state.os, "replace", refuse)
    with pytest.raises(OSError, match="disk full"):
        store.save("entry/item", KeyState(failures=3))
    leftovers = [p.name for p in store.dir.iterdir() if p.name != ".lock"]
    assert leftovers == []
    monkeypatch.undo()
    assert store.load("entry/item").failures == 0
