"""Cross-process turn limits: the cap must bind across real processes.

The unit-level cases pin the file semantics (fail-closed corruption,
idempotent release, pid-reuse reaping); the subprocess cases are the point
of the module -- six independent processes contending for two slots must
never hold three at once, a waiter must time out instead of overrunning,
and a killed holder's slot must come back.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_on_the_fly import agent
from claude_on_the_fly.limits import (
    CrossProcessLimiter,
    LimitsError,
    LimitsTimeoutError,
    default_state_dir,
    process_start_time,
)

SRC_DIR = Path(__file__).resolve().parent.parent / "src"

# Child contender: optionally waits at a barrier file so all contenders hit
# the limiter at once, acquires, records wall-clock hold interval, releases.
_CHILD = """
import argparse, json, sys, time
from pathlib import Path
from claude_on_the_fly.limits import CrossProcessLimiter, LimitsError, LimitsTimeoutError

parser = argparse.ArgumentParser()
parser.add_argument("--state-dir", required=True)
parser.add_argument("--limit", type=int, required=True)
parser.add_argument("--hold", type=float, default=0.5)
parser.add_argument("--timeout", type=float, default=15.0)
parser.add_argument("--result", required=True)
parser.add_argument("--ready")
parser.add_argument("--go")
args = parser.parse_args()

if args.go:
    deadline = time.monotonic() + 30
    while not Path(args.go).exists():
        if time.monotonic() > deadline:
            sys.exit(9)
        time.sleep(0.005)

limiter = CrossProcessLimiter(args.limit, state_dir=Path(args.state_dir))
try:
    lease = limiter.acquire(timeout=args.timeout)
except LimitsTimeoutError:
    Path(args.result).write_text(json.dumps({"error": "timeout"}))
    sys.exit(3)
except LimitsError as exc:
    Path(args.result).write_text(json.dumps({"error": "limits", "detail": str(exc)}))
    sys.exit(4)
acquired_at = time.time()
if args.ready:
    Path(args.ready).write_text(json.dumps({"pid": __import__("os").getpid()}))
time.sleep(args.hold)
lease.release()
Path(args.result).write_text(json.dumps({
    "pid": __import__("os").getpid(),
    "acquired_at": acquired_at,
    "released_at": time.time(),
}))
"""


def spawn_child(
    tmp_path: Path,
    index: int,
    *,
    state_dir: Path,
    limit: int,
    hold: float = 0.5,
    timeout: float = 15.0,
    go: Path | None = None,
    ready: bool = False,
) -> tuple[subprocess.Popen, Path, Path | None]:
    script = tmp_path / "child.py"
    if not script.exists():
        script.write_text(_CHILD, encoding="utf-8")
    result = tmp_path / f"result-{index}.json"
    ready_path = tmp_path / f"ready-{index}.json" if ready else None
    argv = [
        sys.executable,
        str(script),
        "--state-dir",
        str(state_dir),
        "--limit",
        str(limit),
        "--hold",
        str(hold),
        "--timeout",
        str(timeout),
        "--result",
        str(result),
    ]
    if go is not None:
        argv += ["--go", str(go)]
    if ready_path is not None:
        argv += ["--ready", str(ready_path)]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR)
    env.pop("COTF_LIMITS_STATE_DIR", None)
    proc = subprocess.Popen(
        argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    return proc, result, ready_path


def wait_ready(proc: subprocess.Popen, ready_path: Path, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ready_path.exists():
            return
        if proc.poll() is not None:
            _, stderr = proc.communicate()
            raise AssertionError(f"child exited early: {stderr.decode()}")
        time.sleep(0.01)
    raise AssertionError("child never signalled ready")


def finish(proc: subprocess.Popen, result: Path) -> dict:
    _, stderr = proc.communicate(timeout=30)
    assert result.exists(), f"child wrote no result: {stderr.decode()}"
    return json.loads(result.read_text(encoding="utf-8"))


def write_state(state_dir: Path, holders: list[dict]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "turns.json"
    path.write_text(json.dumps({"version": 1, "holders": holders}), encoding="utf-8")
    return path


# -- the cap binds across processes ------------------------------------------


def test_global_cap_across_processes(tmp_path: Path) -> None:
    state_dir = tmp_path / "state" / "limits"
    go = tmp_path / "go"
    children = [
        spawn_child(tmp_path, i, state_dir=state_dir, limit=2, hold=0.5, go=go)
        for i in range(6)
    ]
    try:
        started = time.monotonic()
        go.write_text("go", encoding="utf-8")
        results = [finish(proc, result) for proc, result, _ in children]
        elapsed = time.monotonic() - started
    finally:
        for proc, _, _ in children:
            if proc.poll() is None:
                proc.kill()
    assert all("error" not in r for r in results), results
    assert len({r["pid"] for r in results}) == 6
    # Max simultaneous holders from the recorded hold intervals: releases
    # sort before acquires at equal timestamps.
    events = []
    for r in results:
        events.append((r["acquired_at"], 1))
        events.append((r["released_at"], -1))
    events.sort(key=lambda e: (e[0], e[1]))
    held = peak = 0
    for _, delta in events:
        held += delta
        peak = max(peak, held)
    assert peak == 2, f"cap violated or never contended: peak={peak} {results}"
    # Six 0.5s holds through two slots need three waves.
    assert elapsed >= 1.2
    assert CrossProcessLimiter(2, state_dir=state_dir).holders() == ()


def test_waiter_times_out_then_succeeds_after_release(tmp_path: Path) -> None:
    state_dir = tmp_path / "state" / "limits"
    holder, holder_result, ready = spawn_child(
        tmp_path, 0, state_dir=state_dir, limit=1, hold=1.5, ready=True
    )
    assert ready is not None
    try:
        wait_ready(holder, ready)
        # The parent process is bound by the child's slot too.
        assert CrossProcessLimiter(1, state_dir=state_dir).try_acquire() is None
        contender, contender_result, _ = spawn_child(
            tmp_path, 1, state_dir=state_dir, limit=1, hold=0.1, timeout=0.3
        )
        outcome = finish(contender, contender_result)
        assert contender.returncode == 3
        assert outcome == {"error": "timeout"}
        assert "error" not in finish(holder, holder_result)
    finally:
        if holder.poll() is None:
            holder.kill()
    # Slot free again: a fresh contender gets in immediately.
    late, late_result, _ = spawn_child(
        tmp_path, 2, state_dir=state_dir, limit=1, hold=0.1, timeout=5
    )
    assert "error" not in finish(late, late_result)
    assert late.returncode == 0


def test_killed_holder_slot_is_reaped(tmp_path: Path) -> None:
    state_dir = tmp_path / "state" / "limits"
    holder, _, ready = spawn_child(
        tmp_path, 0, state_dir=state_dir, limit=1, hold=60, ready=True
    )
    assert ready is not None
    try:
        wait_ready(holder, ready)
        limiter = CrossProcessLimiter(1, state_dir=state_dir)
        assert limiter.try_acquire() is None
        holder.kill()
        holder.wait(timeout=10)
        started = time.monotonic()
        lease = limiter.acquire(timeout=5)
        assert time.monotonic() - started < 4
        # The dead holder's record is gone, not just bypassed.
        holders = limiter.holders()
        assert [h["pid"] for h in holders] == [os.getpid()]
        lease.release()
        assert limiter.holders() == ()
    finally:
        if holder.poll() is None:
            holder.kill()


# -- stale-holder identity ----------------------------------------------------


def test_pid_reuse_does_not_pin_slot_but_live_holder_does(tmp_path: Path) -> None:
    state_dir = tmp_path / "state" / "limits"
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        start = process_start_time(sleeper.pid)
        if start is None:
            pytest.skip("platform does not report process start times")
        limiter = CrossProcessLimiter(1, state_dir=state_dir)
        # Same pid, wrong start time: the recorded holder died and the pid
        # was recycled by this unrelated process. The slot must be reaped.
        write_state(
            state_dir,
            [
                {
                    "token": "stale",
                    "pid": sleeper.pid,
                    "start_time": 1.0,
                    "acquired_at": time.time(),
                    "limit": 1,
                }
            ],
        )
        lease = limiter.try_acquire()
        assert lease is not None
        lease.release()
        # Same pid, correct start time: a genuinely live holder. No slot.
        write_state(
            state_dir,
            [
                {
                    "token": "live",
                    "pid": sleeper.pid,
                    "start_time": start,
                    "acquired_at": time.time(),
                    "limit": 1,
                }
            ],
        )
        assert limiter.try_acquire() is None
    finally:
        sleeper.kill()
        sleeper.wait(timeout=10)


def test_strictest_limit_wins(tmp_path: Path) -> None:
    state_dir = tmp_path / "state" / "limits"
    wide = CrossProcessLimiter(4, state_dir=state_dir)
    narrow = CrossProcessLimiter(2, state_dir=state_dir)
    leases = [wide.acquire(timeout=1), wide.acquire(timeout=1)]
    try:
        # Two holders already meet the narrow participant's cap.
        assert narrow.try_acquire() is None
        leases.pop().release()
        narrow_lease = narrow.try_acquire()
        assert narrow_lease is not None
        leases.append(narrow_lease)
        # Now the narrow holder caps even the wide participant at two.
        assert wide.try_acquire() is None
    finally:
        for lease in leases:
            lease.release()


# -- corrupt state fails closed -----------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        "not json at all",
        "",
        "   ",
        json.dumps({"version": 99, "holders": []}),
        json.dumps({"version": 1, "holders": "two"}),
        json.dumps({"version": 1, "holders": [{"token": "x"}]}),
        json.dumps(
            {
                "version": 1,
                "holders": [
                    {
                        "token": "dup",
                        "pid": 123,
                        "start_time": None,
                        "acquired_at": 1.0,
                        "limit": 1,
                    },
                    {
                        "token": "dup",
                        "pid": 124,
                        "start_time": None,
                        "acquired_at": 1.0,
                        "limit": 1,
                    },
                ],
            }
        ),
        json.dumps(
            {
                "version": 1,
                "holders": [
                    {
                        "token": "neg",
                        "pid": -5,
                        "start_time": None,
                        "acquired_at": 1.0,
                        "limit": 1,
                    }
                ],
            }
        ),
    ],
)
def test_corrupt_state_fails_closed(tmp_path: Path, content: str) -> None:
    state_dir = tmp_path / "state" / "limits"
    state_dir.mkdir(parents=True)
    path = state_dir / "turns.json"
    path.write_text(content, encoding="utf-8")
    limiter = CrossProcessLimiter(2, state_dir=state_dir)
    with pytest.raises(LimitsError, match="unusable"):
        limiter.try_acquire()
    # Waiting does not help and must not turn into a timeout or a reset.
    with pytest.raises(LimitsError, match="unusable"):
        limiter.acquire(timeout=0.2)
    assert path.read_text(encoding="utf-8") == content


def test_symlinked_state_file_is_refused(tmp_path: Path) -> None:
    state_dir = tmp_path / "state" / "limits"
    state_dir.mkdir(parents=True)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"version": 1, "holders": []}), encoding="utf-8")
    try:
        (state_dir / "turns.json").symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(LimitsError, match="unusable"):
        CrossProcessLimiter(1, state_dir=state_dir).try_acquire()


# -- release and no-op semantics ----------------------------------------------


def test_release_idempotent_and_never_negative(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "state" / "limits")
    lease = limiter.acquire(timeout=1)
    lease.release()
    lease.release()
    assert lease.released
    # Exactly one slot exists afterwards: double release invented none.
    again = limiter.acquire(timeout=1)
    assert limiter.try_acquire() is None
    again.release()
    assert limiter.holders() == ()


async def test_context_managers(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "state" / "limits")
    with limiter.hold(timeout=1):
        assert limiter.try_acquire() is None
    assert limiter.holders() == ()
    async with limiter.ahold(timeout=1):
        assert len(limiter.holders()) == 1
    assert limiter.holders() == ()


def test_unset_limit_is_noop(tmp_path: Path) -> None:
    state_dir = tmp_path / "never" / "created"
    limiter = CrossProcessLimiter(None, state_dir=state_dir)
    lease = limiter.acquire(timeout=0)
    assert lease.token is None
    lease.release()
    with limiter.hold(timeout=0):
        pass
    assert limiter.holders() == ()
    assert not state_dir.exists()
    assert not (tmp_path / "never").exists()


@pytest.mark.parametrize("bad", [0, -1, True, "2", 1.5])
def test_invalid_limit_rejected(tmp_path: Path, bad: object) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        CrossProcessLimiter(bad, state_dir=tmp_path)  # type: ignore[arg-type]


def test_default_state_dir_shapes(tmp_path: Path) -> None:
    assert default_state_dir(tmp_path, env={}) == tmp_path / "state" / "limits"
    shared = tmp_path / "shared"
    assert (
        default_state_dir(tmp_path, env={"COTF_LIMITS_STATE_DIR": str(shared)})
        == shared
    )
    assert (
        default_state_dir(env={"COTF_DATA_DIR": str(tmp_path)})
        == tmp_path / "state" / "limits"
    )
    # A relative override would resolve per-daemon-cwd and silently split
    # the cap; it is refused instead.
    with pytest.raises(LimitsError, match="absolute"):
        default_state_dir(tmp_path, env={"COTF_LIMITS_STATE_DIR": "relative/dir"})


# -- async behaviour ------------------------------------------------------------


async def test_async_wait_does_not_block_loop_and_cancel_leaks_nothing(
    tmp_path: Path,
) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "state" / "limits")
    held = limiter.acquire(timeout=1)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    waiter = asyncio.create_task(limiter.acquire_async(timeout=30))
    try:
        await asyncio.sleep(0.25)
        assert ticks >= 10, "event loop was blocked while waiting for a slot"
        assert not waiter.done()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    finally:
        tick_task.cancel()
    held.release()
    # The cancelled waiter grabbed nothing on its way out.
    lease = limiter.try_acquire()
    assert lease is not None
    lease.release()


async def test_async_timeout(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(1, state_dir=tmp_path / "state" / "limits")
    held = limiter.acquire(timeout=1)
    try:
        with pytest.raises(LimitsTimeoutError, match="concurrency slot"):
            await limiter.acquire_async(timeout=0.2)
    finally:
        held.release()


# -- agent wiring ---------------------------------------------------------------


@pytest.fixture()
def agent_data_dir(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.delenv("COTF_LIMITS_STATE_DIR", raising=False)
    monkeypatch.delenv("COTF_MAX_CONCURRENT_TURNS", raising=False)
    monkeypatch.delenv("COTF_TURN_TIMEOUT_SECONDS", raising=False)
    agent._TURN_SEMAPHORES.clear()
    yield tmp_path
    agent._TURN_SEMAPHORES.clear()


async def test_agent_unset_limit_uses_the_bundled_default_cap(
    agent_data_dir: Path,
) -> None:
    # Unset no longer means unlimited: the bundled template ships
    # limits.max_concurrent_turns: 4, merged under the operator file,
    # so a slot is acquired (and cross-process state created) even
    # with no operator key and no env spelling.
    slot = await agent._acquire_turn_slot(1)
    assert slot is not None
    await slot.release()


async def test_agent_run_and_compact_bound_by_other_process_slot(
    agent_data_dir: Path, monkeypatch
) -> None:
    monkeypatch.setenv("COTF_MAX_CONCURRENT_TURNS", "1")
    # An external holder (the jobs worker, say) owns the only slot. The
    # local semaphore is free, so only the cross-process layer can block.
    external = CrossProcessLimiter(
        1, state_dir=agent_data_dir / "state" / "limits"
    ).acquire(timeout=1)
    try:
        with pytest.raises(
            TimeoutError, match=r"concurrency slot \(limits\.max_concurrent_turns\)"
        ):
            await agent.run(agent_data_dir, "s", "hi", "slack", timeout=0.3)
        with pytest.raises(TimeoutError, match="concurrency slot"):
            await agent.compact(agent_data_dir, "s", timeout=0.3)
    finally:
        external.release()
    # With the slot free, agent acquires through the shared file and
    # releases back to empty.
    slot = await agent._acquire_turn_slot(2)
    assert slot is not None
    limiter = CrossProcessLimiter(1, state_dir=agent_data_dir / "state" / "limits")
    assert len(limiter.holders()) == 1
    await slot.release()
    assert limiter.holders() == ()


async def test_agent_corrupt_shared_state_fails_closed(
    agent_data_dir: Path, monkeypatch
) -> None:
    monkeypatch.setenv("COTF_MAX_CONCURRENT_TURNS", "1")
    state_dir = agent_data_dir / "state" / "limits"
    state_dir.mkdir(parents=True)
    (state_dir / "turns.json").write_text("garbage", encoding="utf-8")
    with pytest.raises(LimitsError, match="unusable"):
        await agent.run(agent_data_dir, "s", "hi", "slack", timeout=2)
    # The local semaphore was handed back, not leaked by the refusal:
    # once the operator removes the corrupt file, slots flow again.
    (state_dir / "turns.json").unlink()
    slot = await agent._acquire_turn_slot(2)
    assert slot is not None
    await slot.release()
