"""Durable record of the agent process groups a worker owns, so a worker that
dies without unwinding can reap what it left behind.

The hole this fills: `agent._exec` spawns the CLI with `start_new_session=True`,
deliberately — the child leads its own process group, so one `killpg` reaps the
CLI *and* every tool subprocess it forked. The cost is that the child is no
longer reachable from the parent's group. `supervisor.stop()` signals the worker
pid alone and SIGKILLs it after a five-second grace, so a worker that misses
that window dies with a full agent CLI still running under `bypassPermissions`,
with no parent, and with the only record of its pid in the memory of the process
that was just killed.

So the pid goes to disk the moment the group exists, and comes off when it is
reaped. What survives a SIGKILL is a file naming exactly what was orphaned.

Sweeping is the dangerous half — a pid the OS has recycled onto something
unrelated must not be killed — so `sweep` refuses to signal a group whose
current command does not match what was recorded. Being wrong here means
killing a stranger's process, and a missed orphan is merely the status quo.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

from claude_on_the_fly.heartbeat import identity_matches, process_identity, valid_pid
from claude_on_the_fly.logs import ensure_private_dir
from claude_on_the_fly.output_sanitize import mask_secrets

logger = logging.getLogger(__name__)

LEDGER_NAME = "worker.pids"
# `ps` is asked about at most a handful of leftovers, only at startup.
PS_TIMEOUT_S = 5.0


def _process_command(pid: int) -> str | None:
    """The command backing `pid` right now, or None if it is gone/unreadable."""
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("jobs: could not ask ps about pid %d: %s", pid, exc)
        return None
    if result.returncode != 0:
        return None  # no such process
    return result.stdout.strip() or None


def _same_command(recorded: str, actual: str) -> bool:
    """Whether `actual` still looks like the `recorded` command.

    Compared on basenames, since a command may be recorded as a bare name
    resolved through PATH and reported by `ps` as a full path. Equality,
    not prefix: `claude` must not match `claude-evil`, nor a recorded
    `claude-code` an actual `claude`. The one exception is Linux's
    15-character `comm` truncation, where the actual name is exactly
    the first 15 characters of the recorded one.
    """
    recorded_name = (
        os.path.basename(recorded.strip().split()[0]) if recorded.strip() else ""
    )
    actual_name = os.path.basename(actual.strip().split()[0]) if actual.strip() else ""
    if not recorded_name or not actual_name:
        return False
    if recorded_name == actual_name:
        return True
    return len(actual_name) == 15 and recorded_name.startswith(actual_name)


@dataclass(frozen=True)
class _Record:
    pgid: int
    command: str
    start_time: float | None = None
    executable: str | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "pgid": self.pgid,
                "command": self.command,
                "start_time": self.start_time,
                "executable": self.executable,
            }
        )


@dataclass
class ProcessLedger:
    """Agent process groups this worker has running, persisted to `path`.

    Single-writer by construction: `claude-jobs` refuses to start beside a live
    worker, so there is no locking here and none needed.
    """

    path: Path

    # -- agent.ProcessListener -------------------------------------------

    def on_process(self, pgid: int, command: str, running: bool) -> None:
        """Listener for `agent.add_process_listener`."""
        if running:
            self.record(pgid, command)
        else:
            self.forget(pgid)

    # -- writes -----------------------------------------------------------

    def record(self, pgid: int, command: str) -> None:
        """Append a live process group. Best-effort: failing to write the
        ledger must not take down the job that is about to run.

        The identity tuple (pgid, start_time, executable) is captured
        now, while the group is known to be ours: at sweep time a
        recycled pgid running a same-named command is otherwise
        indistinguishable from the orphan. The command is masked --
        argv0 should never carry a credential, and the ledger is not
        the place to discover it did.
        """
        checked = valid_pid(pgid)
        if checked is None:
            logger.warning("jobs: refusing to record invalid pgid %r", pgid)
            return
        identity = process_identity(checked)
        record = _Record(
            pgid=checked,
            command=mask_secrets(command)[0],
            start_time=identity[1] if identity else None,
            executable=identity[2] if identity else None,
        )
        try:
            ensure_private_dir(self.path.parent)
            fd = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as handle:
                    fd = -1
                    handle.write(record.to_json() + "\n")
            finally:
                if fd >= 0:
                    os.close(fd)
        except OSError as exc:
            logger.warning("jobs: could not record process group %d: %s", pgid, exc)

    def forget(self, pgid: int) -> None:
        """Drop a reaped process group."""
        remaining = [entry for entry in self._records() if entry.pgid != pgid]
        self._rewrite(remaining)

    # -- startup sweep ------------------------------------------------------

    def sweep(self) -> int:
        """Kill process groups a previous worker left running. Returns the count.

        Called before the queue is touched: `recover_stale` re-runs whatever was
        in flight, and starting a second copy of a job whose first copy is still
        running is the failure this exists to prevent.
        """
        entries = self._records()
        if not entries:
            return 0
        killed = 0
        for entry in entries:
            pgid, command = entry.pgid, entry.command
            actual = _process_command(pgid)
            if actual is None:
                continue  # already gone: the ordinary case after a clean stop
            if not _same_command(command, actual):
                logger.warning(
                    "jobs: pid %d is now %r, not the recorded %r — leaving it alone",
                    pgid,
                    actual,
                    command,
                )
                continue
            # A recorded identity must still match. Legacy rows with
            # neither half keep the basename-only check above; a row
            # that recorded a start time/executable and cannot
            # re-verify it is a recycled pgid until proven otherwise.
            if (entry.start_time is not None or entry.executable) and not (
                identity_matches(pgid, entry.start_time, entry.executable)
            ):
                logger.warning(
                    "jobs: pid %d identity no longer matches the recorded "
                    "start time/executable — leaving it alone",
                    pgid,
                )
                continue
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError) as exc:
                logger.warning("jobs: could not kill orphaned group %d: %s", pgid, exc)
                continue
            killed += 1
            logger.warning(
                "jobs: killed orphaned agent process group %d (%s) left by a "
                "previous worker",
                pgid,
                command,
            )
        self._rewrite([])
        return killed

    # -- storage ------------------------------------------------------------

    def _records(self) -> list[_Record]:
        """Recorded process groups. Unreadable or malformed lines are
        skipped, never fatal — a corrupt ledger must not stop a worker.

        Strict where the old parser was lenient: pgid must be a
        positive int (JSON true is not pid 1, a string is not a pgid
        this writer wrote), command a string, and a recorded
        start_time/executable must be the shape `record` writes.
        A symlinked ledger is refused outright.
        """
        if self.path.is_symlink():
            logger.warning("jobs: refusing symlinked process ledger %s", self.path)
            return []
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, encoding="utf-8") as handle:
                raw = handle.read()
        except OSError:
            return []
        records: list[_Record] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                if not isinstance(data, dict):
                    raise ValueError("not an object")
                pgid = valid_pid(data.get("pgid"))
                command = data.get("command")
                start_time = data.get("start_time")
                executable = data.get("executable")
                if pgid is None or not isinstance(command, str) or not command:
                    raise ValueError("bad pgid/command")
                if start_time is not None and (
                    isinstance(start_time, bool)
                    or not isinstance(start_time, (int, float))
                    or start_time <= 0
                ):
                    raise ValueError("bad start_time")
                if executable is not None and not isinstance(executable, str):
                    raise ValueError("bad executable")
            except (ValueError, KeyError, TypeError):
                logger.warning("jobs: skipping malformed ledger line: %r", line)
                continue
            records.append(
                _Record(
                    pgid=pgid,
                    command=command,
                    start_time=float(start_time) if start_time is not None else None,
                    executable=executable or None,
                )
            )
        return records

    def _entries(self) -> list[tuple[int, str]]:
        """Recorded (pgid, command) pairs, the historical shape."""
        return [(entry.pgid, entry.command) for entry in self._records()]

    def _rewrite(self, entries: list[_Record]) -> None:
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            ensure_private_dir(self.path.parent)
            fd = os.open(
                tmp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = -1
                    handle.write("".join(entry.to_json() + "\n" for entry in entries))
            finally:
                if fd >= 0:
                    os.close(fd)
            tmp.replace(self.path)
        except OSError as exc:
            logger.warning("jobs: could not rewrite the process ledger: %s", exc)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
