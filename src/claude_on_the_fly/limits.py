"""Cross-process concurrency limits (`limits.max_concurrent_turns`).

The in-process `asyncio.Semaphore` in `agent.py` caps one daemon. It cannot
cap the machine: a chat daemon, the jobs worker (which also runs turns
through `agent.run`), and a second daemon each hold their own semaphore, so
the configured limit was per-process and the real total was the sum. This
module is the shared layer underneath that semaphore: every turn slot is a
record in one JSON file that all participating processes read-modify-write
under an `flock`, so the number of holders across processes never exceeds
the limit.

Where the file lives: ``<DATA_DIR>/state/limits/turns.json`` (plus a
``turns.lock`` that is never renamed, so the flock always covers the same
inode). ``state/`` is the right tree for the same reason claims live there:
it is denied to the agent jail on both platforms, so a jailed turn cannot
forge or erase slots. Processes that share a DATA_DIR (chat daemon + jobs
worker) therefore share the cap with no extra configuration. Daemons with
*separate* DATA_DIRs are isolated by design everywhere else; to cap them
jointly, point ``COTF_LIMITS_STATE_DIR`` at one shared directory in every
daemon's environment. (That variable is read directly from the environment,
not through `settings`: it has no config.yaml spelling yet.)

Semantics, deliberately:

- **Holders, not a counter.** The file lists one record per held slot
  (token, pid, process start time, the holder's configured limit). Release
  removes the caller's token, so a double release is a no-op and the count
  can never go negative or invent a slot.
- **Strictest limit wins.** If participants disagree on the limit, the
  effective cap is the minimum of the acquirer's limit and every current
  holder's. No process's stated cap is ever exceeded globally; raising the
  limit takes effect as old holders drain. Configure the same value
  everywhere to avoid surprises.
- **Stale holders are reaped by pid identity.** A holder whose pid no
  longer exists, is a zombie, or now belongs to a process started at a
  different time (pid reuse) is removed when a waiter needs the slot. The
  start-time check is what makes reuse safe: a recycled pid alone would
  otherwise pin the slot for the unrelated process's lifetime. The minimal
  identity logic mirrors `brokerd.pid_identity` (Linux `/proc` starttime,
  `ps` lstart elsewhere) and is duplicated here rather than imported, so
  this module stays importable without the broker stack and `agent` cannot
  grow an import cycle through it. There is no lease expiry on top: a live
  holder may legitimately hold a slot for a whole turn timeout, and
  expiring it would break the cap exactly when turns run long.
- **Corrupt state fails closed.** An unparseable, malformed, oversized, or
  symlinked state file raises `LimitsError` and refuses the acquire. It is
  never treated as zero holders: silently resetting the count is how a cap
  disappears. The error names the file and the remedy (inspect it, remove
  it while no daemon is running). A filesystem that cannot flock (some NFS
  mounts) likewise refuses, following the heartbeat instance lock.
- **Waiting is polling, not FIFO.** Cross-process waiters retry with
  backoff and jitter; there is no fairness queue between processes, so a
  waiter can in principle be starved by luckier ones until its timeout.
  Within one process `agent` still queues on its semaphore first, which
  keeps local order. The wait budget and timeout error shape are the
  caller's existing ones; this module only enforces the cap.
- **Unset means the safe default, not unlimited (D01).** The bundled
  config seed sets ``limits.max_concurrent_turns: 4`` and bundled defaults
  merge under the operator's file, so an install that never set the key is
  capped at `DEFAULT_MAX_CONCURRENT_TURNS` after upgrade; excess turns
  queue. `resolve_turn_limit` is the program-side spelling of the same
  rule (unset/blank -> the default, never ``None``). An *explicit*
  ``limit=None`` on the limiter remains a no-op for internal/test callers
  that deliberately opt out: it creates no directory, no file, and takes
  no lock. There is no operator-facing "unlimited" spelling.

The read-modify-write itself is synchronous and short. Async callers use
`acquire_async` / `SlotLease.release_async`, which run each attempt in a
worker thread and sleep between attempts, so waiting never blocks the event
loop and a cancelled waiter cannot leak a slot it grabbed mid-cancellation.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Generator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Environment override for the shared state directory (see module docstring).
STATE_DIR_ENV = "COTF_LIMITS_STATE_DIR"

#: Safe default cap on concurrent agent turns (D01). Mirrored by the active
#: ``limits.max_concurrent_turns: 4`` seed in the bundled config.yaml, which
#: is what actually reaches `agent._turn_limit` through settings merging.
DEFAULT_MAX_CONCURRENT_TURNS = 4


def resolve_turn_limit(raw: str | int | None) -> int:
    """The effective turn cap for a configured value; never unlimited.

    Unset/blank resolves to `DEFAULT_MAX_CONCURRENT_TURNS`. A non-integer or
    non-positive value raises `ValueError` rather than degrading to no cap:
    a typo that silently removes the ceiling is the failure D01 closes.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_MAX_CONCURRENT_TURNS
    if isinstance(raw, bool):
        raise ValueError(f"max_concurrent_turns must be an integer, got {raw!r}")
    try:
        limit = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(
            f"max_concurrent_turns must be an integer, got {raw!r}"
        ) from None
    if limit <= 0:
        raise ValueError(
            f"max_concurrent_turns must be a positive integer, got {limit}; "
            "there is no unlimited spelling"
        )
    return limit


_SCHEMA_VERSION = 1
# A holders file is a handful of small records; anything larger is corrupt or
# hostile, and reading it unbounded under the lock would stall every waiter.
_MAX_STATE_BYTES = 1_000_000
_MAX_HOLDERS = 10_000
_NAME_SAFE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]*\Z")
# Start times are recorded and re-read through the same platform source
# (exact tick arithmetic on Linux, one-second `ps` resolution elsewhere), so
# the same process reports the same value; a second of slack only absorbs
# clock-source wobble, and a pid recycled inside that second after the
# original holder died is the accepted residual risk.
_START_TIME_TOLERANCE = 1.0
# How long an "alive" verdict may be reused within one limiter instance.
# Polling waiters would otherwise re-probe every holder on every attempt
# (a `ps` subprocess per holder on macOS). The cost is bounded reap delay.
_ALIVE_CACHE_SECONDS = 0.5
_POLL_INITIAL_SECONDS = 0.02
_POLL_MAX_SECONDS = 0.25


class LimitsError(RuntimeError):
    """The shared limit state is unusable; the acquire is refused.

    Raised instead of degrading to "no holders": a cap that silently
    vanishes on corrupt state is worse than a turn that fails loudly.
    """


class LimitsTimeoutError(TimeoutError):
    """No slot freed up within the caller's wait budget."""


def default_state_dir(
    data_dir: Path | None = None, env: Mapping[str, str] | None = None
) -> Path:
    """The shared limits directory for a daemon.

    ``COTF_LIMITS_STATE_DIR`` wins when set (the multi-DATA_DIR case);
    otherwise ``<data_dir>/state/limits``. With no `data_dir`, the data
    directory resolves as `agent.data_dir_from` does -- duplicated in one
    line rather than imported, because `agent` imports this module.
    """
    resolved = os.environ if env is None else env
    override = (resolved.get(STATE_DIR_ENV) or "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            # A relative path resolves against each daemon's cwd, so two
            # daemons would silently keep separate caps -- the exact
            # failure this module exists to prevent.
            raise LimitsError(
                f"{STATE_DIR_ENV} must be an absolute path, got {override!r}"
            )
        return path
    base = data_dir
    if base is None:
        base = Path(resolved.get("COTF_DATA_DIR") or Path.home() / ".claude-on-the-fly")
    return base / "state" / "limits"


# ---------------------------------------------------------------------------
# Process identity (minimal copy of the brokerd.pid_identity shape)
# ---------------------------------------------------------------------------


def process_start_time(pid: int) -> float | None:
    """Epoch seconds when `pid` started, or None if the platform won't say.

    Raises `ProcessLookupError` when the pid does not exist or is a zombie
    (a killed holder whose parent has not reaped it yet must still free its
    slot), and `PermissionError` when it exists but is not ours to inspect.
    """
    if pid <= 0:
        raise ProcessLookupError(f"invalid pid {pid}")
    if sys.platform.startswith("linux"):
        proc = Path("/proc") / str(pid)
        try:
            stat = (proc / "stat").read_text()
            cmdline = (proc / "cmdline").read_bytes()
        except FileNotFoundError:
            raise ProcessLookupError(f"pid {pid} does not exist") from None
        # comm (field 2) may contain spaces and parens; the remainder after
        # the last ')' starts at field 3 (state), so starttime (field 22)
        # is index 19 of the remainder.
        fields = stat[stat.rindex(")") + 2 :].split()
        if not fields or fields[0] == "Z" or not cmdline.strip(b"\0"):
            raise ProcessLookupError(f"pid {pid} is a zombie or kernel thread")
        try:
            start_ticks = int(fields[22 - 3])
        except (IndexError, ValueError):
            return None
        boot_time = None
        try:
            for line in Path("/proc/stat").read_text().splitlines():
                if line.startswith("btime "):
                    boot_time = int(line.split()[1])
                    break
        except OSError:
            return None
        if boot_time is None:
            return None
        return boot_time + start_ticks / os.sysconf("SC_CLK_TCK")
    # macOS/BSD fallback, as brokerd: `ps` lstart has one-second resolution,
    # which is enough because record and re-check read the same source.
    proc = subprocess.run(
        ["ps", "-p", str(pid), "-o", "state=,lstart="],
        capture_output=True,
        text=True,
        timeout=10,
    )
    line = proc.stdout.strip()
    if proc.returncode != 0 or not line:
        raise ProcessLookupError(f"pid {pid} not found via ps")
    parts = line.split(None, 1)
    if parts[0].startswith("Z"):
        raise ProcessLookupError(f"pid {pid} is a zombie")
    if len(parts) < 2:
        return None
    try:
        return time.mktime(time.strptime(parts[1], "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return None


_self_identity: tuple[int, float | None] | None = None


def _self_start_time() -> float | None:
    """This process's start time, resolved once (fork-safe: keyed by pid)."""
    global _self_identity
    pid = os.getpid()
    if _self_identity is None or _self_identity[0] != pid:
        try:
            start = process_start_time(pid)
        except (OSError, subprocess.SubprocessError):
            start = None
        _self_identity = (pid, start)
    return _self_identity[1]


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Holder:
    token: str
    pid: int
    start_time: float | None
    acquired_at: float
    limit: int

    def to_json(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "pid": self.pid,
            "start_time": self.start_time,
            "acquired_at": self.acquired_at,
            "limit": self.limit,
        }


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


class CrossProcessLimiter:
    """A named concurrency cap shared by every process using one state dir.

    The default limit is `DEFAULT_MAX_CONCURRENT_TURNS` (D01: unset is
    capped, not unlimited). An explicit ``limit=None`` disables the limiter
    entirely (no filesystem access) for internal/test opt-outs.
    Instances are cheap and stateless apart from a short-lived liveness
    cache; construct one per acquire or keep one per daemon, either works.
    """

    def __init__(
        self,
        limit: int | None = DEFAULT_MAX_CONCURRENT_TURNS,
        state_dir: Path | None = None,
        *,
        name: str = "turns",
    ) -> None:
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
        ):
            raise ValueError(f"limit must be a positive integer or None, got {limit!r}")
        if not _NAME_SAFE.match(name):
            raise ValueError(f"limiter name is not path-safe: {name!r}")
        self._limit = limit
        self._name = name
        self._state_dir = state_dir if state_dir is not None else default_state_dir()
        # token -> (monotonic time of verdict, alive). Only "alive" verdicts
        # are cached; a dead verdict removes the holder anyway.
        self._alive_cache: dict[str, tuple[float, bool]] = {}

    @property
    def limit(self) -> int | None:
        return self._limit

    @property
    def state_path(self) -> Path:
        return self._state_dir / f"{self._name}.json"

    @property
    def _lock_path(self) -> Path:
        return self._state_dir / f"{self._name}.lock"

    # -- state file plumbing (all under the flock) --------------------------

    def _corrupt(self, detail: str) -> LimitsError:
        return LimitsError(
            f"shared turn-limit state at {self.state_path} is unusable "
            f"({detail}); refusing to run uncapped. Inspect the file and, "
            "with no daemon running, remove it to reset the limit."
        )

    def _read_holders(self) -> list[_Holder]:
        """Parse the state file. Missing file = no holders; anything else
        malformed is `LimitsError`, never an empty list."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.state_path, flags)
        except FileNotFoundError:
            return []
        except OSError as exc:
            # Includes ELOOP for a symlinked state file: state/ is denied to
            # the jail, so a symlink here is operator error or tampering,
            # and following it would move the cap somewhere unaudited.
            raise self._corrupt(f"cannot open: {exc.strerror or exc}") from exc
        try:
            chunks = []
            remaining = _MAX_STATE_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
        finally:
            os.close(fd)
        if len(raw) > _MAX_STATE_BYTES:
            raise self._corrupt(f"larger than {_MAX_STATE_BYTES} bytes")
        if not raw.strip():
            raise self._corrupt("file is empty")
        try:
            document = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise self._corrupt(f"not valid JSON: {exc}") from exc
        if not isinstance(document, dict):
            raise self._corrupt("top level is not an object")
        if document.get("version") != _SCHEMA_VERSION:
            raise self._corrupt(f"unknown version {document.get('version')!r}")
        entries = document.get("holders")
        if not isinstance(entries, list):
            raise self._corrupt("holders is not a list")
        if len(entries) > _MAX_HOLDERS:
            raise self._corrupt(f"{len(entries)} holders recorded")
        holders: list[_Holder] = []
        seen_tokens: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise self._corrupt("a holder is not an object")
            token = entry.get("token")
            pid = entry.get("pid")
            start_time = entry.get("start_time")
            acquired_at = entry.get("acquired_at")
            limit = entry.get("limit")
            if not isinstance(token, str) or not token:
                raise self._corrupt("a holder has no token")
            if token in seen_tokens:
                raise self._corrupt("duplicate holder token")
            seen_tokens.add(token)
            if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
                raise self._corrupt(f"holder {token[:8]} has invalid pid {pid!r}")
            if start_time is not None and (
                not _is_number(start_time) or start_time <= 0
            ):
                raise self._corrupt(f"holder {token[:8]} has invalid start_time")
            if not _is_number(acquired_at):
                raise self._corrupt(f"holder {token[:8]} has invalid acquired_at")
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                raise self._corrupt(f"holder {token[:8]} has invalid limit")
            holders.append(
                _Holder(
                    token=token,
                    pid=pid,
                    start_time=float(start_time) if start_time is not None else None,
                    acquired_at=float(acquired_at),
                    limit=limit,
                )
            )
        return holders

    def _write_holders(self, holders: list[_Holder]) -> None:
        """Atomically replace the state file (temp + fsync + rename + dir
        fsync), so a crash mid-write leaves the previous count intact."""
        payload = json.dumps(
            {
                "version": _SCHEMA_VERSION,
                "holders": [holder.to_json() for holder in holders],
            },
            sort_keys=True,
        ).encode()
        fd, tmp_name = tempfile.mkstemp(
            dir=self._state_dir, prefix=f".{self._name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.state_path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
        # Persist the rename itself; without this a crash can resurrect the
        # old file and double-count or resurrect a released slot.
        dir_fd = os.open(self._state_dir, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """Hold the exclusive flock for one read-modify-write.

        Blocking flock: holders of the lock do one small file rewrite (plus,
        when the cap is full, holder liveness probes), so contention is
        brief. Async callers run attempts in a thread, so this never blocks
        an event loop. A filesystem that cannot flock refuses outright.
        """
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise LimitsError(
                f"cannot create turn-limit state directory "
                f"{self._state_dir}: {exc.strerror or exc}"
            ) from exc
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self._lock_path, flags, 0o600)
        except OSError as exc:
            raise self._corrupt(
                f"cannot open lock file {self._lock_path}: {exc.strerror or exc}"
            ) from exc
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as exc:
                raise LimitsError(
                    f"cannot lock {self._lock_path} ({exc.strerror or exc}); "
                    "the shared turn limit needs a filesystem with flock "
                    "support, refusing to run uncapped"
                ) from exc
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # -- liveness ------------------------------------------------------------

    def _holder_alive(self, holder: _Holder) -> bool:
        """True unless the holder process is provably gone or recycled.

        Unknowns (permission errors, unreportable start times) count as
        alive: reaping a live holder breaks the cap, while keeping a dead
        one only delays a slot until the next probe can prove it.
        """
        cached = self._alive_cache.get(holder.token)
        now = time.monotonic()
        if cached is not None and now - cached[0] < _ALIVE_CACHE_SECONDS:
            return cached[1]
        alive = self._probe_holder(holder)
        if alive:
            self._alive_cache[holder.token] = (now, True)
        else:
            self._alive_cache.pop(holder.token, None)
        return alive

    def _probe_holder(self, holder: _Holder) -> bool:
        if holder.pid == os.getpid():
            start = _self_start_time()
        else:
            try:
                start = process_start_time(holder.pid)
            except ProcessLookupError:
                return False
            except (OSError, subprocess.SubprocessError):
                return True
        if start is None or holder.start_time is None:
            # The pid exists (or is us) but identity cannot be compared;
            # pid reuse is undetectable on this platform, so keep the slot.
            return True
        return abs(start - holder.start_time) <= _START_TIME_TOLERANCE

    # -- acquire / release ----------------------------------------------------

    def try_acquire(self) -> SlotLease | None:
        """Take a slot if one is free right now; None if the cap is full.

        Raises `LimitsError` on corrupt/unusable state (fail closed).
        """
        if self._limit is None:
            return SlotLease(self, token=None)
        with self._locked():
            holders = self._read_holders()
            cap = min([self._limit, *(holder.limit for holder in holders)])
            if len(holders) >= cap:
                # Full: only now is it worth probing liveness. Stale holders
                # below the cap are harmless and bounded by the cap itself.
                live = [h for h in holders if self._holder_alive(h)]
                if len(live) != len(holders):
                    for holder in holders:
                        if holder not in live:
                            logger.warning(
                                "reaping stale turn-limit slot: pid %d "
                                "(acquired %.0fs ago) is gone",
                                holder.pid,
                                max(0.0, time.time() - holder.acquired_at),
                            )
                    holders = live
                    cap = min([self._limit, *(h.limit for h in holders)])
                    if len(holders) >= cap:
                        self._write_holders(holders)
                        return None
                else:
                    return None
            token = uuid.uuid4().hex
            holders.append(
                _Holder(
                    token=token,
                    pid=os.getpid(),
                    start_time=_self_start_time(),
                    acquired_at=time.time(),
                    limit=self._limit,
                )
            )
            self._write_holders(holders)
            return SlotLease(self, token=token)

    def _release_token(self, token: str) -> None:
        with self._locked():
            holders = self._read_holders()
            remaining = [h for h in holders if h.token != token]
            if len(remaining) != len(holders):
                self._write_holders(remaining)
            # Token absent (already reaped, or state reset by the operator):
            # release is idempotent and must not invent capacity.

    def holders(self) -> tuple[dict[str, Any], ...]:
        """Snapshot of current holder records, for diagnostics and tests."""
        if self._limit is None:
            return ()
        with self._locked():
            return tuple(holder.to_json() for holder in self._read_holders())

    @staticmethod
    def _validate_timeout(timeout: float | None) -> float | None:
        if timeout is None:
            return None
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError(
                f"timeout must be a finite non-negative number or None, got {timeout!r}"
            )
        return float(timeout)

    def acquire(self, timeout: float | None = None) -> SlotLease:
        """Blocking acquire, polling with backoff until `timeout` seconds.

        ``timeout=None`` waits forever; ``timeout=0`` is a single attempt.
        Raises `LimitsTimeoutError` when the budget runs out.
        """
        budget = self._validate_timeout(timeout)
        deadline = None if budget is None else time.monotonic() + budget
        delay = _POLL_INITIAL_SECONDS
        while True:
            lease = self.try_acquire()
            if lease is not None:
                return lease
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LimitsTimeoutError(
                        f"waited {budget:.0f}s for a concurrency slot "
                        f"(limit {self._limit}) and gave up"
                    )
                time.sleep(min(delay, remaining))
            else:
                time.sleep(delay)
            delay = min(delay * 1.5 + random.uniform(0, 0.01), _POLL_MAX_SECONDS)

    async def acquire_async(self, timeout: float | None = None) -> SlotLease:
        """`acquire` without blocking the event loop.

        Each attempt runs in a worker thread (flock and liveness probes are
        blocking calls); between attempts this sleeps asynchronously. If
        the waiter is cancelled while an attempt is in flight, the attempt
        is awaited to completion and any slot it grabbed is released before
        the cancellation propagates -- a cancelled turn must not leak a slot
        for the daemon's lifetime.
        """
        budget = self._validate_timeout(timeout)
        loop = asyncio.get_running_loop()
        deadline = None if budget is None else loop.time() + budget
        delay = _POLL_INITIAL_SECONDS
        while True:
            attempt = asyncio.ensure_future(asyncio.to_thread(self.try_acquire))
            try:
                lease = await asyncio.shield(attempt)
            except asyncio.CancelledError:
                grabbed = None
                with contextlib.suppress(Exception):
                    grabbed = await attempt
                if grabbed is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(grabbed.release)
                raise
            if lease is not None:
                return lease
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise LimitsTimeoutError(
                        f"waited {budget:.0f}s for a concurrency slot "
                        f"(limit {self._limit}) and gave up"
                    )
                await asyncio.sleep(min(delay, remaining))
            else:
                await asyncio.sleep(delay)
            delay = min(delay * 1.5 + random.uniform(0, 0.01), _POLL_MAX_SECONDS)

    @contextlib.contextmanager
    def hold(self, timeout: float | None = None) -> Generator[SlotLease]:
        """Sync context manager: ``with limiter.hold(timeout=...): ...``"""
        lease = self.acquire(timeout)
        try:
            yield lease
        finally:
            lease.release()

    @contextlib.asynccontextmanager
    async def ahold(self, timeout: float | None = None) -> AsyncGenerator[SlotLease]:
        """Async context manager: ``async with limiter.ahold(...): ...``"""
        lease = await self.acquire_async(timeout)
        try:
            yield lease
        finally:
            await lease.release_async()


class SlotLease:
    """One held slot. Release is idempotent; a tokenless lease (limiter
    disabled) never touches the filesystem."""

    def __init__(self, limiter: CrossProcessLimiter, token: str | None) -> None:
        self._limiter = limiter
        self._token = token
        self._released = False

    @property
    def token(self) -> str | None:
        return self._token

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        """Give the slot back. Safe to call repeatedly.

        Raises `LimitsError` if the state file has become corrupt: the slot
        record is left in place (preserving the evidence) and the lease
        stays unreleased so the caller can retry after fixing the file.
        """
        if self._released or self._token is None:
            self._released = True
            return
        self._limiter._release_token(self._token)
        self._released = True

    async def release_async(self) -> None:
        """`release` in a worker thread. If the awaiting task is cancelled,
        the thread still finishes the release in the background."""
        if self._released or self._token is None:
            self._released = True
            return
        await asyncio.shield(asyncio.to_thread(self.release))

    def __enter__(self) -> SlotLease:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    async def __aenter__(self) -> SlotLease:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.release_async()
