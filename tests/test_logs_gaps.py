"""Failure paths of the log layer: permissions, rollover, retention."""

# ruff: noqa: F401, F811  (fixtures imported from sibling test modules)
from __future__ import annotations

import logging
import os
import stat
from datetime import date
from pathlib import Path

import pytest

from claude_on_the_fly import logs

from .test_logs import log_root


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_disable_core_dumps_swallows_a_refused_limit(monkeypatch):
    import resource

    calls = []

    def refuse(which, limits):
        calls.append((which, limits))
        raise ValueError("no such limit")

    monkeypatch.setattr(resource, "setrlimit", refuse)
    assert logs.disable_core_dumps() is None
    assert calls == [(resource.RLIMIT_CORE, (0, 0))]


def test_ensure_private_dir_leaves_dir_alone_when_stat_fails(tmp_path, monkeypatch):
    target = tmp_path / "loose"
    target.mkdir()
    target.chmod(0o755)
    real_stat = Path.stat

    def flaky_stat(self, *args, **kwargs):
        if self == target:
            raise OSError("gone")
        return real_stat(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", lambda self, **kwargs: None)
        patch.setattr(Path, "stat", flaky_stat)
        assert logs.ensure_private_dir(target) == target
    assert _mode(target) == 0o755


def test_ensure_private_dir_warns_and_tightens_a_symlink_target(tmp_path, caplog):
    real = tmp_path / "real"
    real.mkdir()
    real.chmod(0o755)
    link = tmp_path / "link"
    link.symlink_to(real)
    with caplog.at_level(logging.WARNING, logger=logs.logger.name):
        logs.ensure_private_dir(link)
    assert "is a symlink" in caplog.text
    assert _mode(real) == 0o700


def test_ensure_private_dir_reports_a_chmod_it_cannot_do(tmp_path, monkeypatch, caplog):
    target = tmp_path / "loose"
    target.mkdir()
    target.chmod(0o755)

    def refuse(self, mode):
        raise OSError("read-only")

    monkeypatch.setattr(Path, "chmod", refuse)
    with caplog.at_level(logging.WARNING, logger=logs.logger.name):
        logs.ensure_private_dir(target)
    assert "cannot be tightened to 0700: read-only" in caplog.text


def test_tighten_private_tree_ignores_a_missing_root(tmp_path):
    assert logs.tighten_private_tree(tmp_path / "absent") == 0


def test_tighten_private_tree_skips_a_directory_it_cannot_list(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    first = root / "first"
    first.mkdir()
    first.chmod(0o755)
    nested = first / "nested"
    nested.mkdir()
    nested.chmod(0o755)
    real_scandir = os.scandir

    def scandir(path):
        if Path(path) == first:
            raise OSError("denied")
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(logs.os, "scandir", scandir)
        assert logs.tighten_private_tree(root) == 1
    assert _mode(first) == 0o700
    assert _mode(nested) == 0o755  # never reached: its parent was unreadable


class _Entry:
    """A DirEntry whose probes can be made to fail."""

    def __init__(self, path: Path, *, fail_symlink=False, fail_stat=False):
        self.path = str(path)
        self._fail_symlink = fail_symlink
        self._fail_stat = fail_stat

    def is_symlink(self):
        if self._fail_symlink:
            raise OSError("vanished")
        return False

    def is_dir(self, follow_symlinks=True):
        return True

    def stat(self, follow_symlinks=True):
        if self._fail_stat:
            raise OSError("vanished")
        return os.stat(self.path)


def test_tighten_private_tree_skips_an_entry_that_vanishes_mid_scan(
    tmp_path, monkeypatch
):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    ghost = root / "ghost"
    ghost.mkdir()
    ghost.chmod(0o755)
    unstatable = root / "unstatable"
    unstatable.mkdir()
    unstatable.chmod(0o755)
    entries = [
        _Entry(ghost, fail_symlink=True),
        _Entry(unstatable, fail_stat=True),
    ]
    real_scandir = os.scandir

    def scandir(path):
        return entries if Path(path) == root else real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(logs.os, "scandir", scandir)
        assert logs.tighten_private_tree(root) == 0
    assert _mode(ghost) == 0o755
    assert _mode(unstatable) == 0o755


def test_tighten_private_tree_stops_at_the_directory_cap(tmp_path, monkeypatch, caplog):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    for index in range(4):
        (root / f"d{index}").mkdir()
    monkeypatch.setattr(logs, "_TIGHTEN_MAX_DIRS", 2)
    with caplog.at_level(logging.WARNING, logger=logs.logger.name):
        logs.tighten_private_tree(root)
    assert "stopped after 2 directories" in caplog.text


def test_tighten_private_tree_reports_a_chmod_it_cannot_do(
    tmp_path, monkeypatch, caplog
):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    child = root / "child"
    child.mkdir()
    child.chmod(0o755)

    def refuse(self, mode):
        raise OSError("immutable")

    monkeypatch.setattr(Path, "chmod", refuse)
    with caplog.at_level(logging.WARNING, logger=logs.logger.name):
        changed = logs.tighten_private_tree(root)
    assert changed == 0
    assert "cannot tighten" in caplog.text
    assert "immutable" in caplog.text


def _closing_fchmod(monkeypatch):
    """Make fchmod fail and record which descriptors get closed."""
    closed: list[int] = []
    real_close = os.close

    def refuse(fd, mode):
        raise OSError("fchmod refused")

    def record_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(logs.os, "fchmod", refuse)
    monkeypatch.setattr(logs.os, "close", record_close)
    return closed


def test_open_private_append_closes_the_descriptor_when_fchmod_fails(
    tmp_path, monkeypatch
):
    closed = _closing_fchmod(monkeypatch)
    with pytest.raises(OSError, match="fchmod refused"):
        logs.open_private_append(tmp_path / "state.log")
    assert len(closed) == 1


def test_write_private_text_closes_the_descriptor_when_fchmod_fails(
    tmp_path, monkeypatch
):
    closed = _closing_fchmod(monkeypatch)
    with pytest.raises(OSError, match="fchmod refused"):
        logs.write_private_text(tmp_path / "out" / "note.txt", "hello")
    assert len(closed) == 1


def test_log_name_rejects_an_unsafe_role():
    with pytest.raises(ValueError, match="not a safe name"):
        logs.log_name("../escape")


def test_log_name_rejects_an_unsupported_suffix():
    with pytest.raises(ValueError, match=r"suffix '\.txt' is not supported"):
        logs.log_name("slack", suffix=".txt")


def test_log_segment_of_a_foreign_suffix_is_zero():
    assert logs.log_segment(Path("slack-box-2026-01-01.1.txt")) == 0


def test_find_log_ignores_a_symlinked_candidate(log_root):
    log_root.mkdir(parents=True)
    decoy = log_root / "decoy-target"
    decoy.write_text("x")
    link = log_root / "slack-testbox-2099-12-31.log"
    link.symlink_to(decoy)
    assert logs.find_log("slack") == log_root / logs.log_name("slack")


def test_resume_segment_is_zero_when_the_directory_cannot_be_listed(
    log_root,
    monkeypatch,
):
    log_root.mkdir(parents=True)
    handler = logs.DailyRoleFileHandler("slack")
    (log_root / logs.log_name("slack", segment=3)).write_text("x")

    def refuse(self):
        raise OSError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", refuse)
        assert handler._resume_segment(date.today()) == 0
    assert handler._resume_segment(date.today()) == 3
    handler.close()


def test_handler_open_closes_the_descriptor_when_fchmod_fails(
    log_root,
    monkeypatch,
):
    handler = logs.DailyRoleFileHandler("slack")
    closed = _closing_fchmod(monkeypatch)
    with pytest.raises(OSError, match="fchmod refused"):
        handler._open()
    assert len(closed) == 1


def test_coalesce_passes_an_unformattable_record_through(log_root):
    handler = logs.DailyRoleFileHandler("slack")
    record = logging.LogRecord("n", logging.INFO, __file__, 1, "%d", ("text",), None)
    assert handler._coalesce(record) is record
    handler.close()


def test_coalesce_with_a_zero_window_never_suppresses(log_root):
    handler = logs.DailyRoleFileHandler("slack", coalesce_window_s=0)
    record = logging.LogRecord("n", logging.INFO, __file__, 1, "same", (), None)
    assert [handler._coalesce(record) for _ in range(3)] == [record] * 3
    handler.close()


def test_emit_counts_a_flat_fee_for_an_unformattable_record(
    log_root,
    monkeypatch,
):
    monkeypatch.setattr(logging, "raiseExceptions", False)
    handler = logs.DailyRoleFileHandler("slack")
    record = logging.LogRecord("n", logging.INFO, __file__, 1, "%d", ("text",), None)
    handler.emit(record)
    assert handler._segment_bytes == 64
    handler.close()


def test_prune_of_a_missing_directory_removes_nothing(tmp_path):
    assert logs.prune(directory=tmp_path / "absent") == []


def test_prune_over_total_skips_a_file_that_vanished(tmp_path):
    kept = tmp_path / "slack-box-2026-01-01.log"
    kept.write_text("x" * 10)
    ghost = tmp_path / "slack-box-2026-01-02.log"
    named = [
        (ghost, ("slack", "box", "2026-01-02")),
        (kept, ("slack", "box", "2026-01-01")),
    ]
    assert logs._prune_over_total(named, set(), 1000) == []
    assert kept.exists()


def test_prune_over_total_spares_the_live_segment_and_removes_older_ones(tmp_path):
    old = tmp_path / "slack-box-2026-01-01.log"
    live = tmp_path / "slack-box-2026-01-01.1.log"
    old.write_text("x" * 100)
    live.write_text("y" * 100)
    named = [
        (old, ("slack", "box", "2026-01-01")),
        (live, ("slack", "box", "2026-01-01")),
    ]
    removed = logs._prune_over_total(named, set(), 1)
    assert removed == [old]
    assert live.exists()


def test_prune_over_total_moves_on_when_unlink_fails(tmp_path, monkeypatch):
    old = tmp_path / "slack-box-2026-01-01.log"
    live = tmp_path / "slack-box-2026-01-02.log"
    old.write_text("x" * 100)
    live.write_text("y" * 100)
    named = [
        (old, ("slack", "box", "2026-01-01")),
        (live, ("slack", "box", "2026-01-02")),
    ]

    def refuse(self, missing_ok=False):
        raise OSError("busy")

    monkeypatch.setattr(Path, "unlink", refuse)
    assert logs._prune_over_total(named, set(), 1) == []
    assert old.exists()
