"""Workspace sweep: the capacity pass re-verifies each file before unlinking."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from claude_on_the_fly import workspace_retention as retention


def _inbox(tmp_path: Path) -> tuple[Path, list[Path]]:
    """An inbox with three fresh 10-byte files, oldest first (a, b, c)."""
    inbox = tmp_path / "workspaces" / "slack" / "channel" / "ws" / "inbox"
    inbox.mkdir(parents=True)
    files = []
    for age, name in enumerate(("c", "b", "a")):  # a is the oldest
        path = inbox / name
        path.write_bytes(b"x" * 10)
        stamp = path.stat().st_mtime - 100 - age
        os.utime(path, (stamp, stamp))
        files.append(path)
    return inbox, sorted(files, key=lambda p: p.stat().st_mtime)


def _after_scan(monkeypatch: pytest.MonkeyPatch, hook: Callable[[], None]) -> None:
    """Run `hook` between the scan and the capacity pass."""
    real_fwalk = os.fwalk

    def fwalk(*args: Any, **kwargs: Any) -> Iterator[Any]:
        yield from real_fwalk(*args, **kwargs)
        hook()

    monkeypatch.setattr(retention.os, "fwalk", fwalk)


def test_caps_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Inbox caps must be positive"):
        retention.sweep(tmp_path, 30, inbox_max_files=0)
    with pytest.raises(ValueError, match="Inbox caps must be positive"):
        retention.sweep(tmp_path, 30, inbox_max_bytes=0)


def test_capacity_pass_evicts_the_oldest_files_first(tmp_path: Path) -> None:
    _inbox_dir, (oldest, middle, newest) = _inbox(tmp_path)
    assert retention.sweep(tmp_path, 30, apply=True, inbox_max_files=2) == (2, 20)
    assert not oldest.exists() and not middle.exists() and newest.exists()


def test_a_file_touched_since_the_scan_is_not_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scan named one inode at one ctime. A file written to since is a live
    upload, not the one the capacity pass judged, so it is left alone."""
    _inbox_dir, (oldest, middle, newest) = _inbox(tmp_path)
    stamp = oldest.stat().st_mtime

    def touch() -> None:
        oldest.write_bytes(b"y" * 10)  # changes ctime
        os.utime(oldest, (stamp, stamp))

    _after_scan(monkeypatch, touch)
    assert retention.sweep(tmp_path, 30, apply=True, inbox_max_files=2) == (2, 20)
    assert oldest.exists() and not middle.exists() and not newest.exists()


def test_a_file_that_vanished_since_the_scan_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _inbox_dir, (oldest, middle, newest) = _inbox(tmp_path)
    _after_scan(monkeypatch, oldest.unlink)
    assert retention.sweep(tmp_path, 30, apply=True, inbox_max_files=2) == (2, 20)
    assert not oldest.exists() and not middle.exists() and not newest.exists()


def test_a_stop_request_during_the_capacity_pass_removes_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _inbox_dir, files = _inbox(tmp_path)
    scanned = {"done": False}
    _after_scan(monkeypatch, lambda: scanned.update(done=True))
    result = retention.sweep(
        tmp_path,
        30,
        apply=True,
        inbox_max_files=2,
        stopping=lambda: scanned["done"],
    )
    assert result == (0, 0)
    assert all(path.exists() for path in files)
