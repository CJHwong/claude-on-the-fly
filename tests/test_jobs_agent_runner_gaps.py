"""agent_runner retention walks and the unsafe-platform gate.

The retention helpers delete inside agent-writable trees, so each level is
opened dir_fd + O_NOFOLLOW and a refusal at any level means "skip", never
"follow". These pin the skip branches: a descriptor that cannot be opened (a
swap between listing and opening), an entry that cannot be statted, and a
target that stopped being a regular file.
"""

from __future__ import annotations

import errno
import logging
import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from claude_on_the_fly.jobs import agent_runner as runner_mod
from claude_on_the_fly.jobs.agent_runner import (
    OrchestratorAgentRunner,
    prune_keyed_workspaces,
    sweep_outbox_archives,
    sweep_run_workspaces,
)
from claude_on_the_fly.jobs.core import Job

DAY_S = 86400.0


def _sent(root: Path, *parts: str) -> Path:
    """`<root>/workspaces/<parts...>/outbox/.sent`, created."""
    sent = root.joinpath("workspaces", *parts, "outbox", ".sent")
    sent.mkdir(parents=True)
    return sent


def _refuse_child(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make `_open_child_dir` fail for one child name, as a swap would."""
    real = runner_mod._open_child_dir

    def wrapper(parent_fd: int, child: str) -> int | None:
        return None if child == name else real(parent_fd, child)

    monkeypatch.setattr(runner_mod, "_open_child_dir", wrapper)


def _write(path: Path, size: int = 10, age_days: float = 0.0) -> Path:
    path.write_bytes(b"x" * size)
    stamp = time.time() - age_days * DAY_S
    os.utime(path, (stamp, stamp))
    return path


# --- _discard_workspace -------------------------------------------------------


def test_discard_refuses_a_symlinked_workspace(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "precious"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    link = tmp_path / "link"
    link.symlink_to(target)
    with caplog.at_level(logging.WARNING, logger=runner_mod.logger.name):
        runner_mod._discard_workspace(link)
    assert (target / "keep.txt").read_text() == "keep"
    assert link.is_symlink()
    assert "refusing to discard symlinked workspace" in caplog.text


# --- _child_dirs / _sent_dirs -------------------------------------------------


def test_child_dirs_of_a_descriptor_that_is_not_a_directory_is_empty(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "file"
    plain.write_text("x")
    fd = os.open(plain, os.O_RDONLY)
    try:
        assert runner_mod._child_dirs(fd, tmp_path) == []
    finally:
        os.close(fd)


def test_sent_dirs_of_a_missing_root_is_empty(tmp_path: Path) -> None:
    assert runner_mod._sent_dirs(tmp_path / "absent") == []


def test_sent_dirs_finds_both_depths(tmp_path: Path) -> None:
    flat = _sent(tmp_path, "telegram", "ws1")
    nested = _sent(tmp_path, "slack", "channel", "C1")
    assert runner_mod._sent_dirs(tmp_path / "workspaces") == sorted([flat, nested])


def test_sent_dirs_skips_a_platform_that_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _sent(tmp_path, "telegram", "ws1")
    _sent(tmp_path, "slack", "ws2")
    _refuse_child(monkeypatch, "slack")
    assert runner_mod._sent_dirs(tmp_path / "workspaces") == [kept]


def test_sent_dirs_skips_an_aggregate_container_that_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _sent(tmp_path, "slack", "ws-plain")
    _sent(tmp_path, "slack", "channel", "C1")
    _refuse_child(monkeypatch, "channel")
    assert runner_mod._sent_dirs(tmp_path / "workspaces") == [kept]


# --- _collect_sent_files ------------------------------------------------------


def test_collect_of_a_missing_sent_dir_is_empty(tmp_path: Path) -> None:
    assert runner_mod._collect_sent_files(tmp_path / "absent") == ([], [])


def test_collect_survives_a_directory_that_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    _write(sent / "a.txt")

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError(errno.EACCES, "no")

    monkeypatch.setattr(runner_mod.os, "scandir", refuse)
    assert runner_mod._collect_sent_files(sent) == ([], [])


def test_collect_skips_an_entry_it_cannot_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    _write(sent / "boom.txt")
    _write(sent / "fine.txt")
    real_stat = Path.stat

    def stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self.name == "boom.txt":
            raise OSError(errno.EIO, "io")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    files, dirs = runner_mod._collect_sent_files(sent)
    assert [parts for _mtime, _size, parts in files] == [("fine.txt",)]
    assert dirs == []


def test_collect_records_but_does_not_enter_a_subdirectory_it_cannot_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    (sent / "stamp").mkdir()
    _write(sent / "stamp" / "inside.txt")
    _write(sent / "top.txt")
    _refuse_child(monkeypatch, "stamp")
    files, dirs = runner_mod._collect_sent_files(sent)
    assert [parts for _mtime, _size, parts in files] == [("top.txt",)]
    assert dirs == [("stamp",)]


def test_collect_never_follows_a_symlink(tmp_path: Path) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    outside = tmp_path / "outside"
    outside.mkdir()
    _write(outside / "secret.txt")
    (sent / "linked").symlink_to(outside)
    (sent / "linked-file").symlink_to(outside / "secret.txt")
    assert runner_mod._collect_sent_files(sent) == ([], [])


# --- _unlink_under / _rmdir_under --------------------------------------------


def test_unlink_under_a_missing_sent_dir_is_false(tmp_path: Path) -> None:
    assert runner_mod._unlink_under(tmp_path / "absent", ("a.txt",)) is False


def test_unlink_under_a_missing_intermediate_directory_is_false(
    tmp_path: Path,
) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    assert runner_mod._unlink_under(sent, ("missing", "a.txt")) is False


def test_unlink_under_a_missing_file_is_false(tmp_path: Path) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    assert runner_mod._unlink_under(sent, ("gone.txt",)) is False


def test_unlink_under_refuses_a_target_that_is_no_longer_a_regular_file(
    tmp_path: Path,
) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    outside = tmp_path / "outside.txt"
    _write(outside)
    (sent / "swapped").symlink_to(outside)
    (sent / "dir").mkdir()
    assert runner_mod._unlink_under(sent, ("swapped",)) is False
    assert runner_mod._unlink_under(sent, ("dir",)) is False
    assert outside.exists() and (sent / "dir").is_dir()


def test_unlink_under_removes_a_nested_regular_file(tmp_path: Path) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    (sent / "stamp").mkdir()
    _write(sent / "stamp" / "a.txt")
    assert runner_mod._unlink_under(sent, ("stamp", "a.txt")) is True
    assert not (sent / "stamp" / "a.txt").exists()
    assert (sent / "stamp").is_dir()


def test_rmdir_under_a_missing_sent_dir_does_nothing(tmp_path: Path) -> None:
    runner_mod._rmdir_under(tmp_path / "absent", ("a",))


def test_rmdir_under_a_missing_intermediate_directory_does_nothing(
    tmp_path: Path,
) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    runner_mod._rmdir_under(sent, ("missing", "leaf"))
    assert sent.is_dir()


def test_rmdir_under_removes_only_the_named_empty_leaf(tmp_path: Path) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    (sent / "outer" / "leaf").mkdir(parents=True)
    runner_mod._rmdir_under(sent, ("outer", "leaf"))
    assert not (sent / "outer" / "leaf").exists()
    assert (sent / "outer").is_dir()


def test_rmdir_under_leaves_a_directory_that_is_not_empty(tmp_path: Path) -> None:
    sent = _sent(tmp_path, "slack", "ws")
    (sent / "outer" / "leaf").mkdir(parents=True)
    _write(sent / "outer" / "leaf" / "keep.txt")
    runner_mod._rmdir_under(sent, ("outer", "leaf"))
    assert (sent / "outer" / "leaf" / "keep.txt").exists()


# --- sweep_outbox_archives ----------------------------------------------------


def test_outbox_sweep_with_no_workspaces_dir_removes_nothing(tmp_path: Path) -> None:
    assert sweep_outbox_archives(tmp_path) == []


def test_outbox_sweep_moves_on_when_one_file_cannot_be_unlinked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the byte cap, a file the walk cannot unlink is skipped and the cap is
    still enforced on the next oldest one."""
    sent = _sent(tmp_path, "slack", "ws")
    oldest = _write(sent / "a.txt", size=10, age_days=3)
    newer = _write(sent / "b.txt", size=10, age_days=2)
    real = runner_mod._unlink_under

    def unlink_under(path: Path, parts: tuple[str, ...]) -> bool:
        return False if parts == ("a.txt",) else real(path, parts)

    monkeypatch.setattr(runner_mod, "_unlink_under", unlink_under)
    removed = sweep_outbox_archives(tmp_path, keep_days=0, max_total_bytes=15)
    assert removed == [newer]
    assert oldest.exists() and not newer.exists()


# --- prune_keyed_workspaces ---------------------------------------------------


def _keyed(root: Path, platform: str, name: str, age_days: float) -> Path:
    workspace = root / "workspaces" / platform / name
    workspace.mkdir(parents=True)
    stamp = time.time() - age_days * DAY_S
    os.utime(workspace, (stamp, stamp))
    return workspace


def test_prune_is_off_for_a_non_positive_cap(tmp_path: Path) -> None:
    kept = _keyed(tmp_path, "jobs", "a", 5)
    assert prune_keyed_workspaces(tmp_path, max_per_platform=0) == []
    assert kept.is_dir()


def test_prune_with_no_workspaces_dir_removes_nothing(tmp_path: Path) -> None:
    assert prune_keyed_workspaces(tmp_path, max_per_platform=1) == []


def test_prune_does_nothing_when_the_root_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _keyed(tmp_path, "jobs", "a", 5)
    _keyed(tmp_path, "jobs", "b", 4)
    monkeypatch.setattr(runner_mod, "_open_dir", lambda _path: None)
    assert prune_keyed_workspaces(tmp_path, max_per_platform=1) == []
    assert kept.is_dir()


def test_prune_skips_a_platform_that_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = [
        _keyed(tmp_path, "jobs", name, age) for name, age in (("a", 5), ("b", 4))
    ]
    oldest = _keyed(tmp_path, "slack", "old", 9)
    newest = _keyed(tmp_path, "slack", "new", 1)
    _refuse_child(monkeypatch, "jobs")
    assert prune_keyed_workspaces(tmp_path, max_per_platform=1) == [oldest]
    assert all(path.is_dir() for path in refused) and newest.is_dir()


# --- sweep_run_workspaces -----------------------------------------------------


def _old_run(root: Path, platform: str = "jobs") -> Path:
    run = root / "workspaces" / platform / "__runs" / "dead"
    run.mkdir(parents=True)
    stamp = time.time() - 40 * DAY_S
    os.utime(run, (stamp, stamp))
    return run


def test_run_sweep_does_nothing_when_the_root_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _old_run(tmp_path)
    monkeypatch.setattr(runner_mod, "_open_dir", lambda _path: None)
    assert sweep_run_workspaces(tmp_path, days=30) == []
    assert old.is_dir()


def test_run_sweep_skips_a_platform_that_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = _old_run(tmp_path, "jobs")
    swept = _old_run(tmp_path, "cron")
    _refuse_child(monkeypatch, "jobs")
    assert sweep_run_workspaces(tmp_path, days=30) == [swept]
    assert refused.is_dir() and not swept.exists()


def test_run_sweep_keeps_every_keyed_workspace_by_default(tmp_path: Path) -> None:
    """A keyed workspace is a job's continuity, and the docs promise it is never
    swept. A hidden 500-per-platform cap broke that promise on upgrade: on
    2026-12-19 it deleted 324 workspaces on the deployed host before the jobs
    daemon was stopped. The cap is now opt-in through `jobs.keyed_workspace_max`."""
    # One past the old hidden cap, so the old default would have deleted one.
    keyed = [_keyed(tmp_path, "cron", f"key-{age}", age) for age in range(1, 502)]
    assert sweep_run_workspaces(tmp_path, days=30) == []
    assert all(path.is_dir() for path in keyed)


def test_run_sweep_applies_the_keyed_cap_only_when_set(tmp_path: Path) -> None:
    oldest = _keyed(tmp_path, "cron", "oldest", 300)
    older = _keyed(tmp_path, "cron", "older", 200)
    newest = _keyed(tmp_path, "cron", "newest", 1)
    sweep_run_workspaces(tmp_path, days=30, keyed_max=1)
    assert not oldest.exists() and not older.exists()
    assert newest.is_dir()


def test_the_sweeps_skip_a_workspace_a_running_job_uses(tmp_path: Path) -> None:
    """The sweep also runs daily while jobs run. A one-shot job with no time
    limit can outlive the age cutoff, and a keyed job can sit at the bottom
    of the recency order, so each deletion asks whether a job holds it."""
    busy_run = _old_run(tmp_path, "cron")
    idle_run = _old_run(tmp_path, "jobs")
    busy_key = _keyed(tmp_path, "cron", "busy", 300)
    idle_key = _keyed(tmp_path, "cron", "idle", 200)
    _keyed(tmp_path, "cron", "newest", 1)
    busy = {busy_run, busy_key}

    removed = sweep_run_workspaces(
        tmp_path, days=30, keyed_max=1, in_use=lambda path: path in busy
    )

    assert removed == [idle_run]
    assert busy_run.is_dir() and busy_key.is_dir()
    assert not idle_key.exists()


def test_run_sweep_survives_a_failing_outbox_sweep_and_a_failing_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Retention must never take the worker down: both bounded sweeps may blow
    up and the age sweep still runs."""
    old = _old_run(tmp_path)

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(runner_mod, "sweep_outbox_archives", explode)
    monkeypatch.setattr(runner_mod, "prune_keyed_workspaces", explode)
    with caplog.at_level(logging.ERROR, logger=runner_mod.logger.name):
        assert sweep_run_workspaces(tmp_path, days=30, keyed_max=1) == [old]
    assert "outbox archive sweep failed" in caplog.text
    assert "keyed workspace prune failed" in caplog.text
    assert not old.exists()


# --- the unsafe-platform gate -------------------------------------------------


@pytest.mark.parametrize("platform", ["../escape", "a/b", "", ".hidden"])
async def test_a_job_with_an_unsafe_platform_never_reaches_the_agent(
    tmp_path: Path, platform: str, caplog: pytest.LogCaptureFixture
) -> None:
    runner = OrchestratorAgentRunner(data_dir=tmp_path)
    job = Job(id="1-a", prompt="p", origin={"channel": "C1"}, platform=platform)
    with (
        patch("claude_on_the_fly.jobs.agent_runner.agent.run") as run,
        caplog.at_level(logging.ERROR, logger=runner_mod.logger.name),
    ):
        result = await runner.run(job)
    assert result.ok is False
    assert result.text == f"Job failed: unsafe platform {platform!r}"
    run.assert_not_called()
    assert "refusing unsafe platform" in caplog.text
    assert not (tmp_path / "workspaces").exists()
