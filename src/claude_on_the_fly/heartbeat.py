"""Heartbeat writer — each daemon writes a small JSON file every few seconds
so the TUI can detect liveness without an IPC channel.

State file lives at ~/.claude-on-the-fly/state/<frontend>.json.

Liveness contract (consumed by tui.state.snapshot):
    alive = (now - last_heartbeat) < staleness_threshold[frontend]
            AND process_exists(pid)

`process_exists` and `live_pid` evaluate that contract here rather than in the
TUI, because a daemon needs it too — to refuse to start a second copy of itself
— and daemons must not import the `tui` package.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from uuid import uuid4

from claude_on_the_fly.agent import DATA_DIR
from claude_on_the_fly.logs import ensure_private_dir

logger = logging.getLogger(__name__)

STATE_DIR = DATA_DIR / "state"
DEFAULT_INTERVAL_S = 5.0
# How recent a heartbeat must be for its pid to count as alive. Generous
# relative to DEFAULT_INTERVAL_S so a daemon briefly starved of the event loop
# is not declared dead.
DEFAULT_LIVENESS_WINDOW_S = 30.0
# Bound on one extra_provider call (D13). The provider runs on a single
# dedicated thread; a call that overruns this budget does not block the
# heartbeat (the last good extra, or {}, is written instead) and no second
# call is queued behind it, so a hung provider costs one thread, not one
# per interval, and never stalls liveness.
EXTRA_PROVIDER_TIMEOUT_S = 2.0

# The only frontends that may own heartbeat/lock state. The name is
# joined into a filename, so anything else -- a traversal spelling
# above all -- is refused rather than sanitised into a different file.
KNOWN_FRONTENDS = frozenset({"slack", "telegram", "cron", "jobs"})
# A frontend name becomes a state filename. The supervisor keeps the
# strict whitelist of daemons it may signal; heartbeat itself only
# requires a safe single path segment, so a new frontend (or a test
# platform) can heartbeat before the supervisor learns it, while a
# traversal spelling still cannot choose the file.
_FRONTEND_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*$")


def _require_frontend_segment(frontend: str) -> str:
    if not isinstance(frontend, str) or not _FRONTEND_SEGMENT.match(frontend):
        raise ValueError(f"unsafe frontend name: {frontend!r}")
    return frontend


def valid_pid(value: object) -> int | None:
    """`value` as a pid, or None: a positive int, and not a bool.

    JSON `true` parses to Python True, which is an int subclass equal
    to 1 -- a heartbeat or ledger carrying it must not read as pid 1.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def process_start_time(pid: int) -> float | None:
    """Epoch seconds when `pid` started, or None if unknowable/gone.

    Linux reads /proc (starttime ticks + boot time); elsewhere `ps`
    lstart, one-second resolution, which is enough because record and
    re-check read the same source. A zombie reports None: it is not a
    live daemon whatever its pid file says.
    """
    if valid_pid(pid) is None:
        return None
    if sys.platform.startswith("linux"):
        proc = Path("/proc") / str(pid)
        try:
            stat_text = (proc / "stat").read_text()
            cmdline = (proc / "cmdline").read_bytes()
        except OSError:
            return None
        fields = stat_text[stat_text.rindex(")") + 2 :].split()
        if not fields or fields[0] == "Z" or not cmdline.strip(b"\0"):
            return None
        try:
            start_ticks = int(fields[22 - 3])
            boot_time = None
            for line in Path("/proc/stat").read_text().splitlines():
                if line.startswith("btime "):
                    boot_time = int(line.split()[1])
                    break
            if boot_time is None:
                return None
            return boot_time + start_ticks / os.sysconf("SC_CLK_TCK")
        except (IndexError, ValueError, OSError):
            return None
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "state=,lstart="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    line = result.stdout.strip()
    if result.returncode != 0 or not line:
        return None
    parts = line.split(None, 1)
    if parts[0].startswith("Z") or len(parts) < 2:
        return None
    try:
        return time.mktime(time.strptime(parts[1], "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return None


def process_executable(pid: int) -> str | None:
    """Resolved executable path of `pid`, or None if unknowable/gone."""
    if valid_pid(pid) is None:
        return None
    if sys.platform.startswith("linux"):
        try:
            return os.readlink(f"/proc/{pid}/exe")
        except OSError:
            return None
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    comm = result.stdout.strip()
    return comm or None


def process_identity(pid: int) -> tuple[int, float | None, str | None] | None:
    """(pid, start_time, executable) for a live process, else None.

    The tuple is the identity a pid file alone cannot give: a recycled
    pid differs in start time, a spoofed argv0 differs in executable.
    Either half may be None on a platform that will not say; callers
    comparing a recorded identity treat a missing half as unverified,
    never as a match.
    """
    checked = valid_pid(pid)
    if checked is None or not process_exists(checked):
        return None
    return (checked, process_start_time(checked), process_executable(checked))


def identity_matches(
    pid: int,
    recorded_start: object,
    recorded_executable: object,
) -> bool:
    """Whether live `pid` still matches a recorded identity.

    Only the recorded halves are checked, so a legacy heartbeat with
    neither still answers on pid+freshness alone; a recorded half
    that cannot be re-read now is a mismatch (unverified), because
    the alternative is trusting a pid the OS may have recycled.
    """
    identity = process_identity(pid)
    if identity is None:
        return False
    _pid, start, executable = identity
    if (
        isinstance(recorded_start, (int, float))
        and not isinstance(recorded_start, bool)
        and (start is None or abs(start - float(recorded_start)) > 1.0)
    ):
        return False
    if isinstance(recorded_executable, str) and recorded_executable:
        if executable is None:
            return False
        # Recorded from /proc exe or a resolved sys.executable; compare
        # resolved paths, falling back to basename for the ps-comm
        # shape (a bare name) on non-Linux.
        if os.path.isabs(recorded_executable) and os.path.isabs(executable):
            if os.path.realpath(recorded_executable) != os.path.realpath(executable):
                return False
        elif os.path.basename(recorded_executable) != os.path.basename(executable):
            return False
    return True


def resolved_runtime_dir(executable: str) -> str | None:
    """The real directory a Python entry point lives in, symlinks followed.

    The `bin` directory rather than the binary: a virtualenv's python is often
    a symlink to one shared system interpreter, which would make every release
    look identical. None when the path cannot be resolved, which reads as
    "cannot tell" to every caller rather than as a difference.
    """
    try:
        return str(Path(executable).parent.resolve())
    except (OSError, RuntimeError):
        return None


class InstanceAlreadyClaimed(RuntimeError):
    """A second daemon tried to own the same frontend state."""

    def __init__(self, frontend: str, holder: str = "unknown") -> None:
        super().__init__(
            f"{frontend} daemon is already running (instance lock held by {holder})"
        )
        self.frontend = frontend
        self.holder = holder


class InstanceLockUnavailable(RuntimeError):
    """The state directory cannot hold the lock that makes ownership exclusive."""

    def __init__(self, frontend: str, lock_path: Path, cause: OSError) -> None:
        super().__init__(
            f"cannot lock {lock_path} for the {frontend} daemon ({cause}); "
            "the state directory is on a filesystem without file locking. "
            "Point DATA_DIR at a local disk."
        )
        self.frontend = frontend
        self.lock_path = lock_path


def _package_version() -> str:
    try:
        return version("claude-on-the-fly")
    except PackageNotFoundError:
        return "unknown"


def _utcnow_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def process_exists(pid: int) -> bool:
    """True if a process with this pid is currently running.

    Uses signal 0, which performs no-op delivery but raises if the process is
    gone (or we lack permission to signal it). For our purpose (single-user
    macOS dev tool), permission errors are vanishingly rare.
    """
    if valid_pid(pid) is None:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def live_pid(
    frontend: str,
    *,
    state_dir: Path | None = None,
    liveness_window_s: float = DEFAULT_LIVENESS_WINDOW_S,
) -> int | None:
    """The pid of a live daemon for `frontend`, or None if none is running.

    Both halves of the liveness contract are required. The freshness check
    alone would trust a heartbeat from a process that has since died; the pid
    check alone would trust a pid the OS has recycled onto something unrelated,
    which for a startup guard means refusing to ever start again.

    Any unreadable, unparseable, or incomplete state file reads as "nothing
    running": this answers "may I start?", and a corrupt file is not evidence
    that something else holds the resource.
    """
    if not isinstance(frontend, str) or not _FRONTEND_SEGMENT.match(frontend):
        return None
    path = (state_dir or STATE_DIR) / f"{frontend}.json"
    if path.is_symlink():
        return None
    try:
        payload = json.loads(path.read_text())
        pid = valid_pid(payload["pid"])
        last = datetime.strptime(payload["last_heartbeat"], "%Y-%m-%dT%H:%M:%SZ")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if pid is None or not isinstance(payload, dict):
        return None
    age_s = (datetime.now(UTC) - last.replace(tzinfo=UTC)).total_seconds()
    if age_s > liveness_window_s or age_s < -liveness_window_s:
        return None
    if not process_exists(pid):
        return None
    # A recorded identity must still match: freshness plus a recycled
    # pid is exactly the false-alive this contract exists to refuse.
    if not identity_matches(
        pid,
        payload.get("process_start_time"),
        payload.get("process_executable"),
    ):
        return None
    return pid


class HeartbeatWriter:
    """Writes a JSON heartbeat to disk on a fixed cadence.

    Use as a long-lived asyncio task:

        writer = HeartbeatWriter("telegram")
        task = asyncio.create_task(writer.run())
        # ... on shutdown ...
        task.cancel()
    """

    def __init__(
        self,
        frontend: str,
        *,
        state_dir: Path | None = None,
        interval_s: float = DEFAULT_INTERVAL_S,
        extra_provider: Callable[[], dict] | None = None,
        pid: int | None = None,
        extra_timeout_s: float = EXTRA_PROVIDER_TIMEOUT_S,
    ) -> None:
        _require_frontend_segment(frontend)
        self._frontend = frontend
        self._state_dir = state_dir or STATE_DIR
        self._interval_s = interval_s
        self._extra_provider = extra_provider
        checked_pid = valid_pid(pid) if pid is not None else os.getpid()
        if checked_pid is None:
            raise ValueError(f"pid must be a positive int, got {pid!r}")
        self._pid = checked_pid
        # Identity of the process this heartbeat vouches for, captured
        # once: (start_time, executable) beside the pid is what lets a
        # reader tell this daemon from a recycled pid later. Only for
        # our own pid -- a writer constructed for another pid (tests)
        # cannot vouch for that process's start.
        if self._pid == os.getpid():
            self._process_start_time = process_start_time(self._pid)
            self._process_executable = process_executable(self._pid) or str(
                Path(sys.executable).resolve()
            )
        else:
            self._process_start_time = None
            self._process_executable = None
        self._started_at = _utcnow_iso()
        self._version = _package_version()
        self._executable = sys.executable
        # Resolved once, here, while this process is starting. `sys.executable`
        # under a managed launcher is the symlink path (`.../current/.venv/bin/
        # python`), so resolving it later answers "where does current point
        # NOW" rather than "which release is this process running". A reader
        # comparing two live resolutions of one symlink can never see a
        # difference, however many releases have come and gone.
        self._resolved_executable = resolved_runtime_dir(sys.executable)
        self._path = self._state_dir / f"{frontend}.json"
        self._lock_path = self._state_dir / f"{frontend}.instance.lock"
        self._lock_fd: int | None = None
        self._instance_id = uuid4().hex
        # The daemon's sandbox status, or a function returning it. A function
        # is called on every write, because the routing is live and
        # `cotf sandbox status` must see it as it is now.
        self.sandbox: dict | Callable[[], dict] | None = None
        self._last_sandbox: dict | None = None
        self._extra_timeout_s = extra_timeout_s
        # (done event, result holder) for the one outstanding provider call.
        self._extra_pending: tuple[threading.Event, dict] | None = None
        self._last_extra: dict = {}

    @property
    def path(self) -> Path:
        return self._path

    def claim(self) -> None:
        """Atomically acquire process-lifetime ownership of this frontend."""
        if self._lock_fd is not None:
            return
        ensure_private_dir(self._state_dir)
        # O_NOFOLLOW: a planted symlink at the lock path must not
        # redirect the flock (and the pid write) onto another file.
        fd = os.open(
            self._lock_path,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            os.close(fd)
            raise
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                holder = os.read(fd, 128).decode(errors="replace").strip()
            except OSError:
                holder = "unknown"
            os.close(fd)
            raise InstanceAlreadyClaimed(self._frontend, holder or "unknown") from None
        except OSError as exc:
            # A state dir on a filesystem without flock (some NFS and FUSE
            # mounts) raises ENOLCK/EOPNOTSUPP rather than BlockingIOError.
            # Catching only the latter leaked this fd and stopped every daemon
            # on an install that worked before the lock existed.
            #
            # Refusing rather than degrading is deliberate: the whole point of
            # the claim is that two daemons cannot both own one frontend, and a
            # mount that cannot answer the question cannot be assumed to say no.
            os.close(fd)
            raise InstanceLockUnavailable(self._frontend, self._lock_path, exc) from exc
        try:
            os.ftruncate(fd, 0)
            os.write(fd, str(self._pid).encode())
            os.fsync(fd)
        except Exception:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            raise
        self._lock_fd = fd

    def release(self) -> None:
        """Release a lock acquired by :meth:`claim`. Idempotent."""
        fd = self._lock_fd
        if fd is None:
            return
        self._lock_fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def set_extra_provider(self, provider: Callable[[], dict] | None) -> None:
        """Attach data that was not available when the instance was claimed."""
        self._extra_provider = provider
        self._last_extra = {}

    def _extra(self) -> dict:
        """The provider's dict, bounded by `extra_timeout_s` (D13).

        Runs on one dedicated daemon thread (daemon so a hung provider
        cannot block interpreter exit the way an executor thread would).
        A provider that raises propagates (the historical contract: no
        heartbeat file that tick, logged by the caller). A provider that
        merely hangs does not: after the budget the last good value is
        returned, and while that call is still outstanding no new call is
        started, so threads cannot pile up one per interval.
        """
        provider = self._extra_provider
        if provider is None:
            return {}
        pending = self._extra_pending
        if pending is not None and pending[0].is_set():
            # A previously timed-out call eventually finished: harvest it
            # so its value (or failure) is not silently dropped.
            self._extra_pending = None
            holder = pending[1]
            if "error" in holder:
                logger.warning(
                    "heartbeat extra_provider for %s failed late: %s",
                    self._frontend,
                    holder["error"],
                )
            else:
                self._last_extra = holder.get("value", {})
        elif pending is not None:
            logger.warning(
                "heartbeat extra_provider for %s still running; "
                "writing last known extra",
                self._frontend,
            )
            return self._last_extra
        done = threading.Event()
        holder: dict = {}

        def call() -> None:
            try:
                holder["value"] = provider()
            except BaseException as exc:  # surfaced on the writing thread
                holder["error"] = exc
            finally:
                done.set()

        self._extra_pending = (done, holder)
        threading.Thread(
            target=call,
            name=f"heartbeat-{self._frontend}-extra",
            daemon=True,
        ).start()
        if not done.wait(timeout=self._extra_timeout_s):
            logger.warning(
                "heartbeat extra_provider for %s exceeded %.1fs; "
                "writing last known extra",
                self._frontend,
                self._extra_timeout_s,
            )
            return self._last_extra
        self._extra_pending = None
        if "error" in holder:
            raise holder["error"]
        self._last_extra = holder.get("value", {})
        return self._last_extra

    def _sandbox_status(self) -> dict | None:
        """The sandbox status now, or the last good one if reading it fails."""
        source = self.sandbox
        if source is None or isinstance(source, dict):
            return source
        try:
            self._last_sandbox = source()
        except Exception as exc:
            logger.warning(
                "heartbeat: sandbox status for %s unavailable: %s", self._frontend, exc
            )
        return self._last_sandbox

    def write_once(self) -> None:
        """Synchronous single write — used at startup and from the run loop.

        Exceptions are caught and logged; a failed heartbeat write should
        never crash the host daemon.
        """
        try:
            ensure_private_dir(self._state_dir)
            extra = self._extra()
            payload = {
                "frontend": self._frontend,
                "pid": self._pid,
                "process_start_time": self._process_start_time,
                "process_executable": self._process_executable,
                "process_group": os.getpgrp() if self._pid == os.getpid() else None,
                "started_at": self._started_at,
                "last_heartbeat": _utcnow_iso(),
                "version": self._version,
                "executable": self._executable,
                "resolved_executable": self._resolved_executable,
                "instance_id": self._instance_id,
                "extra": extra,
                "sandbox": self._sandbox_status(),
            }
            tmp = self._path.with_name(
                f"{self._path.name}.{self._pid}.{self._instance_id}.tmp"
            )
            # O_EXCL|O_NOFOLLOW at 0600: the staging file carries the
            # same pid/identity material as the heartbeat itself, and
            # a predictable staging name must not be a symlink plant.
            fd = os.open(
                tmp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = -1
                    handle.write(json.dumps(payload))
            finally:
                if fd >= 0:
                    os.close(fd)
            tmp.replace(self._path)
            logger.debug("heartbeat: wrote %s pid=%d", self._frontend, self._pid)
        except Exception as exc:
            logger.warning("heartbeat write failed for %s: %s", self._frontend, exc)

    def remove_owned(self) -> None:
        """Remove the heartbeat only if it still belongs to this writer."""
        if self._path.is_symlink():
            return
        try:
            payload = json.loads(self._path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        if payload.get("instance_id") != self._instance_id:
            return
        with contextlib.suppress(FileNotFoundError):
            self._path.unlink()

    async def run(self) -> None:
        """Loop until cancelled, writing the heartbeat every interval_s seconds.

        The first write happens immediately so the TUI sees the daemon alive
        right after startup, not after the first sleep.

        Writes run in a worker thread (D13): the provider wait and the file
        I/O must not block the event loop the heartbeat is vouching for.
        """
        await asyncio.to_thread(self.write_once)
        try:
            while True:
                await asyncio.sleep(self._interval_s)
                await asyncio.to_thread(self.write_once)
        except asyncio.CancelledError:
            logger.debug("heartbeat cancelled for %s", self._frontend)
            raise
