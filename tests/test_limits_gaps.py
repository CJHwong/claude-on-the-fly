"""Gap tests for limits.py: platform probes, state validation, failure paths.

The cross-process suite pins the contention behaviour with real
subprocesses, which coverage does not measure. These cases run the same
branches in-process: the Linux /proc reader through a fake proc tree, the
`ps` fallback through a canned result, and each fail-closed refusal of a
malformed holder record.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from claude_on_the_fly import limits
from claude_on_the_fly.limits import (
    CrossProcessLimiter,
    LimitsError,
    LimitsTimeoutError,
    process_start_time,
    resolve_turn_limit,
)

DEAD_PID = 2_000_000_000


def write_state(state_dir: Path, holders: list[Any]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "turns.json"
    path.write_text(json.dumps({"version": 1, "holders": holders}), encoding="utf-8")
    return path


def holder_record(token: object = "tok-1", **overrides: object) -> dict:
    record: dict = {
        "token": token,
        "pid": os.getpid(),
        "start_time": None,
        "acquired_at": time.time(),
        "limit": 1,
    }
    record.update(overrides)
    return record


# -- resolve_turn_limit ---------------------------------------------------------


def test_resolve_turn_limit_refuses_a_boolean() -> None:
    # bool is an int subclass; True would otherwise silently mean a cap of 1.
    with pytest.raises(ValueError, match="must be an integer"):
        resolve_turn_limit(True)


# -- process_start_time ----------------------------------------------------------


def test_process_start_time_rejects_non_positive_pid() -> None:
    with pytest.raises(ProcessLookupError, match="invalid pid 0"):
        process_start_time(0)


@pytest.fixture
def fake_proc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A Linux host as far as `process_start_time` can tell."""
    root = tmp_path / "proc"
    root.mkdir()
    real_path = limits.Path

    def redirected(*parts: str) -> Path:
        first = str(parts[0])
        if first == "/proc" or first.startswith("/proc/"):
            return real_path(str(root) + first[len("/proc") :], *parts[1:])
        return real_path(*parts)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(limits, "Path", redirected)
    return root


def write_proc(
    root: Path,
    pid: int,
    *,
    state: str = "S",
    comm: str = "my (odd) name",
    start_ticks: str = "5000",
    cmdline: bytes = b"python\0",
    field_count: int = 50,
) -> None:
    fields = ["0"] * field_count
    fields[0] = state
    if field_count > 19:
        fields[19] = start_ticks
    entry = root / str(pid)
    entry.mkdir()
    (entry / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
    (entry / "cmdline").write_bytes(cmdline)


def test_process_start_time_linux_adds_ticks_to_boot_time(fake_proc: Path) -> None:
    write_proc(fake_proc, 42, comm="a ) b (c")
    (fake_proc / "stat").write_text("cpu 1 2 3\nbtime 1000\nprocs_running 1\n")

    ticks_per_second = os.sysconf("SC_CLK_TCK")
    assert process_start_time(42) == 1000 + 5000 / ticks_per_second


def test_process_start_time_linux_missing_pid_is_a_lookup_error(
    fake_proc: Path,
) -> None:
    with pytest.raises(ProcessLookupError, match="pid 77 does not exist"):
        process_start_time(77)


@pytest.mark.parametrize(
    ("kwargs", "label"),
    [
        ({"state": "Z"}, "zombie"),
        ({"cmdline": b"\0\0"}, "kernel thread"),
    ],
)
def test_process_start_time_linux_zombie_and_kernel_thread_are_gone(
    fake_proc: Path, kwargs: dict, label: str
) -> None:
    write_proc(fake_proc, 9, **kwargs)
    with pytest.raises(ProcessLookupError, match="zombie or kernel thread"):
        process_start_time(9)


def test_process_start_time_linux_unparseable_stat_reports_none(
    fake_proc: Path,
) -> None:
    write_proc(fake_proc, 5, field_count=10)
    assert process_start_time(5) is None
    write_proc(fake_proc, 6, start_ticks="not-a-number")
    assert process_start_time(6) is None


def test_process_start_time_linux_without_btime_reports_none(fake_proc: Path) -> None:
    write_proc(fake_proc, 8)
    # No /proc/stat at all.
    assert process_start_time(8) is None
    # A /proc/stat with no btime line.
    (fake_proc / "stat").write_text("cpu 1 2 3\nprocs_running 1\n")
    assert process_start_time(8) is None


def fake_ps(monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int = 0) -> None:
    monkeypatch.setattr(
        limits.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout=stdout, returncode=returncode),
    )


def test_process_start_time_ps_fallback_parses_lstart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    fake_ps(monkeypatch, "S Tue Jan  2 03:04:05 2024\n")
    expected = time.mktime(
        time.strptime("Tue Jan  2 03:04:05 2024", "%a %b %d %H:%M:%S %Y")
    )
    assert process_start_time(123) == expected


def test_process_start_time_ps_fallback_failure_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    fake_ps(monkeypatch, "", returncode=1)
    with pytest.raises(ProcessLookupError, match="not found via ps"):
        process_start_time(123)
    fake_ps(monkeypatch, "Z+ Tue Jan  2 03:04:05 2024")
    with pytest.raises(ProcessLookupError, match="is a zombie"):
        process_start_time(123)
    # State only, no lstart column: the pid exists but has no readable start.
    fake_ps(monkeypatch, "S")
    assert process_start_time(123) is None
    # An lstart the locale renders in a shape we cannot parse.
    fake_ps(monkeypatch, "S yesterday around noon")
    assert process_start_time(123) is None


def test_self_start_time_degrades_to_none_when_the_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(pid: int) -> float:
        raise PermissionError("no ps for you")

    monkeypatch.setattr(limits, "_self_identity", None)
    monkeypatch.setattr(limits, "process_start_time", refuse)

    assert limits._self_start_time() is None
    assert limits._self_identity == (os.getpid(), None)


# -- state validation: every malformed record fails closed ---------------------------


def test_oversized_state_file_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "s"
    path = write_state(state_dir, [holder_record()])
    monkeypatch.setattr(limits, "_MAX_STATE_BYTES", 20)
    limiter = CrossProcessLimiter(1, state_dir=state_dir)

    with pytest.raises(LimitsError, match="larger than 20 bytes"):
        limiter.try_acquire()
    assert path.exists()


def test_top_level_array_is_refused(tmp_path: Path) -> None:
    state_dir = tmp_path / "s"
    state_dir.mkdir()
    (state_dir / "turns.json").write_text("[]")
    with pytest.raises(LimitsError, match="top level is not an object"):
        CrossProcessLimiter(1, state_dir=state_dir).try_acquire()


def test_too_many_holders_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "s"
    write_state(state_dir, [holder_record("a"), holder_record("b")])
    monkeypatch.setattr(limits, "_MAX_HOLDERS", 1)
    with pytest.raises(LimitsError, match="2 holders recorded"):
        CrossProcessLimiter(5, state_dir=state_dir).try_acquire()


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("not-an-object", "a holder is not an object"),
        (holder_record(token=""), "a holder has no token"),
        (holder_record(token=None), "a holder has no token"),
        (holder_record(start_time="soon"), "invalid start_time"),
        (holder_record(start_time=-5), "invalid start_time"),
        (holder_record(acquired_at="yesterday"), "invalid acquired_at"),
        (holder_record(limit=0), "invalid limit"),
        (holder_record(limit=True), "invalid limit"),
        (holder_record(pid=-3), "invalid pid"),
    ],
)
def test_malformed_holder_record_is_refused(
    tmp_path: Path, entry: object, message: str
) -> None:
    state_dir = tmp_path / "s"
    path = write_state(state_dir, [entry])
    before = path.read_text()

    with pytest.raises(LimitsError, match=message):
        CrossProcessLimiter(3, state_dir=state_dir).try_acquire()
    # The evidence stays on disk for the operator.
    assert path.read_text() == before


# -- write / lock failures -----------------------------------------------------------


def test_failed_replace_leaves_no_temp_file_and_no_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "s"
    limiter = CrossProcessLimiter(2, state_dir=state_dir)

    def explode(src: object, dst: object) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(limits.os, "replace", explode)
    with pytest.raises(OSError, match="disk full"):
        limiter.try_acquire()

    monkeypatch.undo()
    assert not limiter.state_path.exists()
    assert [p.name for p in state_dir.glob(".*.tmp")] == []
    # The failed write did not consume a slot.
    assert limiter.try_acquire() is not None


def test_unusable_state_directory_is_refused(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    limiter = CrossProcessLimiter(1, state_dir=blocker / "limits")

    with pytest.raises(LimitsError, match="cannot create turn-limit state directory"):
        limiter.try_acquire()


def test_symlinked_lock_file_is_refused(tmp_path: Path) -> None:
    state_dir = tmp_path / "s"
    state_dir.mkdir()
    target = tmp_path / "elsewhere.lock"
    target.write_text("")
    (state_dir / "turns.lock").symlink_to(target)

    with pytest.raises(LimitsError, match="cannot open lock file"):
        CrossProcessLimiter(1, state_dir=state_dir).try_acquire()


def test_filesystem_without_flock_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_locks(fd: int, operation: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(limits.fcntl, "flock", no_locks)
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")

    with pytest.raises(LimitsError, match="needs a filesystem with flock"):
        limiter.try_acquire()
    assert not limiter.state_path.exists()


# -- liveness: unknowns keep the slot ------------------------------------------------


@pytest.mark.parametrize(
    "probe_error",
    [PermissionError("not ours"), subprocess.TimeoutExpired("ps", 10)],
)
def test_unreadable_holder_keeps_its_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, probe_error: Exception
) -> None:
    state_dir = tmp_path / "s"
    write_state(state_dir, [holder_record(pid=DEAD_PID, start_time=100.0)])

    def refuse(pid: int) -> float:
        raise probe_error

    monkeypatch.setattr(limits, "process_start_time", refuse)
    limiter = CrossProcessLimiter(1, state_dir=state_dir)

    assert limiter.try_acquire() is None
    assert [h["token"] for h in limiter.holders()] == ["tok-1"]


def test_holder_without_comparable_identity_keeps_its_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "s"
    # Recorded without a start time: pid reuse cannot be ruled out, so keep it.
    write_state(state_dir, [holder_record(pid=DEAD_PID, start_time=None)])
    monkeypatch.setattr(limits, "process_start_time", lambda pid: 555.0)
    limiter = CrossProcessLimiter(1, state_dir=state_dir)
    assert limiter.try_acquire() is None

    # The platform could not report a start time now.
    write_state(state_dir, [holder_record(pid=DEAD_PID, start_time=100.0)])
    monkeypatch.setattr(limits, "process_start_time", lambda pid: None)
    limiter = CrossProcessLimiter(1, state_dir=state_dir)
    assert limiter.try_acquire() is None


def test_reaping_a_stale_holder_can_still_leave_the_cap_full(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state_dir = tmp_path / "s"
    write_state(
        state_dir,
        [
            holder_record("dead-one", pid=DEAD_PID, start_time=100.0, limit=2),
            holder_record("live-one", limit=2),
            holder_record("live-two", limit=2),
        ],
    )

    real = limits.process_start_time

    def probe(pid: int) -> float | None:
        if pid == DEAD_PID:
            raise ProcessLookupError("gone")
        return real(pid)

    monkeypatch.setattr(limits, "process_start_time", probe)
    limiter = CrossProcessLimiter(2, state_dir=state_dir)

    with caplog.at_level(logging.WARNING, logger=limits.logger.name):
        assert limiter.try_acquire() is None

    assert "reaping stale turn-limit slot" in caplog.text
    # The reap was persisted even though the caller still got no slot.
    assert [h["token"] for h in limiter.holders()] == ["live-one", "live-two"]


# -- timeouts ------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), True])
def test_invalid_timeout_is_refused(tmp_path: Path, bad: float) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")
    with pytest.raises(ValueError, match="finite non-negative"):
        limiter.acquire(timeout=bad)


def test_none_timeout_is_accepted_as_wait_forever() -> None:
    assert CrossProcessLimiter._validate_timeout(None) is None
    assert CrossProcessLimiter._validate_timeout(3) == 3.0


def test_sync_acquire_gives_up_when_the_budget_runs_out(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")
    held = limiter.acquire(timeout=0)

    with pytest.raises(LimitsTimeoutError, match="gave up"):
        limiter.acquire(timeout=0.05)
    assert len(limiter.holders()) == 1
    held.release()


def test_sync_acquire_without_a_budget_waits_for_a_release(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")
    held = limiter.acquire(timeout=0)
    threading.Timer(0.15, held.release).start()

    started = time.monotonic()
    lease = limiter.acquire(timeout=None)

    assert time.monotonic() - started >= 0.1
    assert lease.token is not None
    assert [h["token"] for h in limiter.holders()] == [lease.token]
    lease.release()


# -- async acquire -------------------------------------------------------------------


async def test_async_acquire_without_a_budget_waits_for_a_release(
    tmp_path: Path,
) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")
    held = limiter.acquire(timeout=0)
    threading.Timer(0.15, held.release).start()

    lease = await limiter.acquire_async(timeout=None)

    assert [h["token"] for h in limiter.holders()] == [lease.token]
    await lease.release_async()
    assert limiter.holders() == ()


async def _cancel_mid_attempt(
    limiter: CrossProcessLimiter, monkeypatch: pytest.MonkeyPatch, *, fail: bool
) -> None:
    started = threading.Event()
    real = limiter.try_acquire

    def slow_attempt():
        started.set()
        time.sleep(0.2)
        if fail:
            raise LimitsError("state went bad mid-attempt")
        return real()

    monkeypatch.setattr(limiter, "try_acquire", slow_attempt)
    task = asyncio.ensure_future(limiter.acquire_async())
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancel_while_an_attempt_is_in_flight_releases_the_grabbed_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")

    await _cancel_mid_attempt(limiter, monkeypatch, fail=False)

    monkeypatch.undo()
    assert limiter.holders() == ()
    assert limiter.try_acquire() is not None


async def test_cancel_while_an_attempt_fails_still_propagates_the_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")

    await _cancel_mid_attempt(limiter, monkeypatch, fail=True)

    monkeypatch.undo()
    assert limiter.holders() == ()


# -- SlotLease -----------------------------------------------------------------------


async def test_release_async_is_a_noop_for_tokenless_and_released_leases(
    tmp_path: Path,
) -> None:
    disabled = CrossProcessLimiter(None)
    tokenless = await disabled.acquire_async()
    assert tokenless.token is None
    await tokenless.release_async()
    assert tokenless.released

    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")
    lease = limiter.try_acquire()
    assert lease is not None
    lease.release()
    await lease.release_async()
    assert lease.released
    assert limiter.holders() == ()


def test_lease_is_a_sync_context_manager(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")
    lease = limiter.try_acquire()
    assert lease is not None

    with lease as entered:
        assert entered is lease
        assert len(limiter.holders()) == 1

    assert lease.released
    assert limiter.holders() == ()


async def test_lease_is_an_async_context_manager(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "s")
    lease = limiter.try_acquire()
    assert lease is not None

    async with lease as entered:
        assert entered is lease
        assert len(limiter.holders()) == 1

    assert lease.released
    assert limiter.holders() == ()


# -- construction --------------------------------------------------------------------


@pytest.mark.parametrize("name", ["../escape", "a/b", "", "-leading-dash", "sp ace"])
def test_limiter_name_must_be_path_safe(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="not path-safe"):
        CrossProcessLimiter(1, state_dir=tmp_path, name=name)


def test_named_limiter_keeps_its_own_state_file(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(3, state_dir=tmp_path, name="jobs")
    assert limiter.limit == 3
    assert limiter.state_path == tmp_path / "jobs.json"
