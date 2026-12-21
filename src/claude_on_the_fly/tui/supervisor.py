"""Process supervisor — spawn detached daemons, stop them, find them again.

Liveness model:
- Heartbeat file (~/.claude-on-the-fly/state/<frontend>.json) is the source of
  truth for pid and aliveness. The daemon writes it; anyone can read it.
- PID file (~/.claude-on-the-fly/state/<frontend>.pid) is a "we spawned this"
  marker that lets the TUI claim ownership across restarts. Optional — if a
  daemon was started outside the TUI (e.g. `uv run claude-telegram` in a shell),
  there's no PID file but the heartbeat still works.
- The handles of the daemons *this* process started are held in `_spawned`, and
  `reap()` polls them. Only a parent can reap its own child, so this is the only
  way an exited daemon stops being a zombie, and a zombie answers `os.kill(pid,
  0)` as alive for every process on the machine. See `reap`.

Spawn semantics: detached via os.setsid (subprocess.Popen start_new_session=True),
stdout/stderr redirected to per-frontend log files so the child survives TUI
exit. We spawn via `sys.executable -m <module>` so the pid is the real Python
interpreter — not a `uv run` launcher — and so heartbeat writes start
immediately. After Popen, spawn blocks until the daemon writes its first
heartbeat (or a timeout fires), so callers get a real "did it start" signal.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from claude_on_the_fly import checks, envfile, logs, settings
from claude_on_the_fly.agent import DATA_DIR
from claude_on_the_fly.checks import CheckResult
from claude_on_the_fly.heartbeat import (
    STATE_DIR,
    identity_matches,
    process_identity,
    valid_pid,
)
from claude_on_the_fly.tui.state import process_exists as _process_exists

logger = logging.getLogger(__name__)

DEFAULT_ENV_FILE = DATA_DIR / ".env"
LOG_DIR = DATA_DIR / "logs"
FORCE_GRACE_S = 5.0
# The grace a stop gives when it wants the daemon's interruption notices to
# land. A chat frontend spends up to `orchestrator.SHUTDOWN_NOTICE_BUDGET_S`
# posting them and the job worker the same again for its own, so 5s (which
# predates the notices and is what --force still uses) would SIGKILL the daemon
# mid-sentence.
SAFE_GRACE_S = 20.0
DEFAULT_SPAWN_TIMEOUT_S = 20.0
KILL_POLL_INTERVAL_S = 0.1
HEARTBEAT_POLL_INTERVAL_S = 0.1
HEARTBEAT_FRESH_WINDOW_S = 30.0

RESTART_COMMAND_SETTING = "COTF_DAEMONS_RESTART_COMMAND"
# The one placeholder a restart command may carry.
FRONTEND_PLACEHOLDER = "{frontend}"

# Handles for the daemons this process started, so that it can reap them.
#
# Only a parent can. `os.kill(pid, 0)` is true for a zombie, so a daemon that
# exited reads as alive to every process on the machine until its parent cleans
# up, including a `claude-tui upgrade` running somewhere else, which then waits
# out its whole grace on a daemon that is already gone. `_has_exited` cannot fix
# that from the outside: `waitpid` refuses a process that is not its child. So
# the parent keeps the handle and `reap()` polls it.
#
# A lock because `resume` spawns from a thread pool.
_spawned: dict[int, subprocess.Popen] = {}
_spawned_lock = threading.Lock()


def _last_running_file() -> Path:
    """Resolved lazily so tests can monkeypatch STATE_DIR."""
    return STATE_DIR / "last_running.json"


# Frontend name → module path runnable via `python -m`. Skips the `uv run`
# launcher (saves ~3s of startup delay) and gives us the real interpreter pid.
_FRONTEND_MODULE: dict[str, str] = {
    "telegram": "claude_on_the_fly.telegram",
    "slack": "claude_on_the_fly.slack",
    "cron": "claude_on_the_fly.cron",
    "jobs": "claude_on_the_fly.jobs.cli",
}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SupervisorError(Exception):
    """Base for all supervisor failures."""


@dataclass
class PreflightFailed(SupervisorError):
    """Preflight refused the spawn. results is the structured CheckResult list."""

    frontend: str
    results: list[CheckResult]

    def __str__(self) -> str:
        bad = [r for r in self.results if checks.is_blocking(r)]
        if not bad:
            return f"preflight failed for {self.frontend}"
        first = bad[0]
        return f"{self.frontend}: {first.name} — {first.detail}"


class AlreadyRunning(SupervisorError):
    """Refusing to spawn — heartbeat says one is already alive."""

    def __init__(self, frontend: str, pid: int) -> None:
        super().__init__(f"{frontend} already running (pid {pid})")
        self.frontend = frontend
        self.pid = pid


class NotRunning(SupervisorError):
    """stop() called but no live daemon found."""


class SpawnTimeout(SupervisorError):
    """Child did not write a heartbeat within the timeout. Child has been killed."""

    def __init__(
        self,
        frontend: str,
        pid: int,
        log_path: Path,
        *,
        log_tail: str = "",
        exited: bool = False,
        returncode: int | None = None,
    ) -> None:
        self.frontend = frontend
        self.pid = pid
        self.log_path = log_path
        self.log_tail = log_tail
        self.exited = exited
        self.returncode = returncode
        msg = f"{frontend} {self.cause} (pid {pid}); see {log_path}"
        if log_tail:
            msg += f"\n--- last lines ---\n{log_tail}"
        super().__init__(msg)

    @property
    def cause(self) -> str:
        """What actually happened, in one line.

        A crash and a hang are different failures and send an operator looking
        in different places, so the wording has to tell them apart. Callers with
        no room for the tail show this instead.
        """
        if self.exited:
            return f"exited (rc={self.returncode}) before heartbeat"
        return "did not heartbeat within timeout"


class RestartCommandFailed(SupervisorError):
    """The operator's restart command exited non-zero.

    Carries the tail of its output. The command is the operator's own, so the
    reason it failed is only in there, and a bare exit code sends them to a
    shell to reproduce it.
    """

    def __init__(
        self, frontend: str, command: str, returncode: int, output: str
    ) -> None:
        tail = "\n".join(output.strip().splitlines()[-5:])
        message = f"{frontend}: `{command}` failed (exit {returncode})"
        if tail:
            message += f"\n--- last lines ---\n{tail}"
        super().__init__(message)
        self.frontend = frontend
        self.command = command
        self.returncode = returncode


class DaemonDidNotComeBack(SupervisorError):
    """A restart command succeeded, but no new daemon wrote a heartbeat.

    Nothing here owns the daemon's log, so this points at the service manager's
    instead of carrying a tail the way SpawnTimeout does.
    """

    def __init__(self, frontend: str, command: str, timeout_s: float) -> None:
        super().__init__(
            f"{frontend}: `{command}` finished, but no heartbeat within "
            f"{timeout_s:.0f}s. Read the service manager's log for that unit."
        )
        self.frontend = frontend
        self.command = command


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_frontend(frontend: str) -> str:
    """`frontend` if it is a supervisable daemon, else raise.

    The name is joined into state/log filenames and substituted into
    the operator's restart command template (run through a shell), so
    an unlisted name is refused outright: a traversal spelling must
    not choose a pid file, and a shell metacharacter must not reach
    the restart command.
    """
    if frontend not in _FRONTEND_MODULE:
        raise ValueError(f"unknown frontend: {frontend!r}")
    return frontend


def _read_text_nofollow(path: Path) -> str | None:
    """File text, or None if missing/unreadable/a symlink."""
    if path.is_symlink():
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return None


def _read_json_nofollow(path: Path) -> dict | None:
    text = _read_text_nofollow(path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _write_private_atomic(path: Path, text: str) -> None:
    """Atomic 0600 write via a staging file that cannot be a symlink plant."""
    logs.ensure_private_dir(path.parent)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
    finally:
        if fd >= 0:
            os.close(fd)
    tmp.replace(path)


def _pid_file(frontend: str) -> Path:
    return STATE_DIR / f"{_require_frontend(frontend)}.pid"


def _heartbeat_file(frontend: str) -> Path:
    return STATE_DIR / f"{_require_frontend(frontend)}.json"


def _stdout_file(frontend: str) -> Path:
    """Where this spawn's inherited stdout/stderr goes.

    Same `<role>-<host>-<date>` contract as the log files so retention can see
    it; `logs.prune` never removes the newest capture per (role, host), since a
    live daemon still holds it open.
    """
    logs.ensure_private_dir(LOG_DIR)
    return logs.log_file(
        _require_frontend(frontend), suffix=".stdout", directory=LOG_DIR
    )


def _resolve_pid(frontend: str) -> int | None:
    """Heartbeat first, PID file fallback. None if neither has a valid pid.

    Valid means a positive int and not a bool (JSON true is not pid
    1), from a regular file that is not a symlink. A pid-file value
    must be plain decimal digits -- `+42`, `42.0` and `42\nevil` are
    not shapes this writer produces.
    """
    _require_frontend(frontend)
    data = _read_json_nofollow(_heartbeat_file(frontend))
    if data is not None:
        pid = valid_pid(data.get("pid"))
        if pid is not None:
            return pid
    text = _read_text_nofollow(_pid_file(frontend))
    if text is not None:
        stripped = text.strip()
        if stripped.isdigit():
            return valid_pid(int(stripped))
    return None


def _write_pid(frontend: str, pid: int) -> None:
    checked = valid_pid(pid)
    if checked is None:
        raise ValueError(f"pid must be a positive int, got {pid!r}")
    _write_private_atomic(_pid_file(frontend), str(checked))


def _remove_pid(frontend: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        _pid_file(frontend).unlink()


def _remove_heartbeat(frontend: str) -> None:
    """Delete the heartbeat file. A daemon unlinks its own on a clean exit, but
    a force-killed one never runs that cleanup — leaving a stale heartbeat whose
    pid reads as alive (os.kill(pid, 0) is true for an unreaped zombie), so the
    TUI shows it running, then broken as the timestamp ages. Removing it here
    makes a stopped daemon read as stopped immediately."""
    with contextlib.suppress(FileNotFoundError):
        _heartbeat_file(frontend).unlink()


def _has_exited(pid: int) -> bool:
    """True when this pid is gone, reaping it first if it is our own child.

    `os.kill(pid, 0)` is true for a child that exited and was never reaped, so a
    daemon that shut down cleanly reads as alive for as long as it stays a
    zombie. `spawn` hands its `Popen` to nobody, so nothing was reaping ours: a
    `stop` spent its whole grace polling a process that was already gone, then
    SIGKILLed the corpse. Measured on this machine, that turned a 1s shutdown
    into a 22s stop, and an upgrade stops every frontend.

    `waitpid` is the only call that can tell the truth about our own children,
    and it is what reaps them. A daemon this process did not spawn raises
    ChildProcessError, and `os.kill` is still the right answer for that one: it
    was reparented, so its new parent reaps it.
    """
    if valid_pid(pid) is None:
        return True
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return True
    except ChildProcessError:
        pass
    return not _process_exists(pid)


def restart_command(frontend: str) -> str | None:
    """The operator's command for bringing this frontend up, or None.

    Set when a service manager owns the daemons rather than this process.
    Stopping one works either way, because a service manager leaves a
    deliberately stopped daemon alone. Starting one does not: without this, the
    replacement is a child of whoever ran the upgrade, so the manager's unit
    reads inactive while an unsupervised copy serves traffic. Measured on a
    systemd host, the unit does not come back on its own either, because systemd
    treats that external SIGTERM as a clean exit.

    `{frontend}` is replaced with the frontend name, so one template covers
    every unit. Nothing else about the deployment is assumed: systemd, launchd
    and a container runtime are each just a command here.
    """
    _require_frontend(frontend)
    template = settings.get(RESTART_COMMAND_SETTING, "").strip()
    if not template:
        return None
    return template.replace(FRONTEND_PLACEHOLDER, frontend)


def _start_via_command(
    frontend: str,
    command: str,
    *,
    timeout_s: float,
    runner=subprocess.run,
) -> int:
    """Run a restart command and wait for the daemon it starts. Returns its pid.

    Always waits, unlike the Popen path: the manager starts the daemon
    asynchronously, so its pid is only knowable once it heartbeats, and a
    `spawn` that returned earlier would report a start that has not happened.
    The stale heartbeat goes first, or the outgoing daemon's file would read as
    the new one.
    """
    with contextlib.suppress(FileNotFoundError):
        _heartbeat_file(frontend).unlink()

    logger.info("%s: starting via %r", frontend, command)
    completed = runner(command, shell=True, check=False, capture_output=True, text=True)
    if completed.returncode != 0:
        raise RestartCommandFailed(
            frontend,
            command,
            completed.returncode,
            (completed.stdout or "") + (completed.stderr or ""),
        )

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _heartbeat_fresh(frontend):
            pid = _resolve_pid(frontend)
            if pid is not None:
                _write_pid(frontend, pid)
                logger.info("%s: up as pid=%d via %r", frontend, pid, command)
                return pid
        time.sleep(HEARTBEAT_POLL_INTERVAL_S)
    raise DaemonDidNotComeBack(frontend, command, timeout_s)


def reap() -> int:
    """Reap daemons this process started that have since exited. Returns the count.

    The parent has to do this itself. Until it does, an exited daemon is a
    zombie, and `os.kill(pid, 0)` reports a zombie as alive to everybody. That
    is what makes a `claude-tui upgrade` in another process wait out its whole
    grace on a daemon that has already gone: it is not the parent, so it cannot
    reap, and the kernel will not tell it the truth.

    Cheap enough for a tick: one `poll()` per daemon this process started and
    has not yet reaped. Polling is also what reaps, so the entries clear
    themselves.
    """
    with _spawned_lock:
        handles = list(_spawned.items())

    reaped = 0
    for pid, proc in handles:
        if proc.poll() is None:
            continue
        with _spawned_lock:
            _spawned.pop(pid, None)
        reaped += 1

    if reaped:
        logger.debug("reaped %d exited daemon(s)", reaped)
    return reaped


def _load_env(env_file: Path | None) -> dict[str, str]:
    """Merge os.environ with the env file (if it exists). File wins on conflicts.

    Kept as the spawn path's name for the operation; the operation itself lives
    in `envfile` so `transcript` and `checks` can ask the same question without
    importing the TUI.
    """
    return envfile.merged(env_file)


def _spawn_preflight(frontend: str, resolved_env: Mapping[str, str]) -> None:
    """Validate a prospective daemon from the process that will spawn it."""
    effective_env = settings.environment(resolved_env)
    results = checks.check_frontend(frontend, effective_env)
    if frontend in {*checks.CHAT_FRONTENDS, "jobs"}:
        results += checks.check_backend_runtime_access(effective_env)
    if not checks.all_ok(results):
        raise PreflightFailed(frontend=frontend, results=results)


def _heartbeat_fresh(frontend: str, *, expected_pid: int | None = None) -> bool:
    """True iff a fresh heartbeat exists and belongs to ``expected_pid``."""
    data = _read_json_nofollow(_heartbeat_file(frontend))
    if data is None:
        return False
    if expected_pid is not None and valid_pid(data.get("pid")) != expected_pid:
        return False
    last = data.get("last_heartbeat")
    if not isinstance(last, str):
        return False
    try:
        dt = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    age = (datetime.now(UTC) - dt).total_seconds()
    return -HEARTBEAT_FRESH_WINDOW_S < age < HEARTBEAT_FRESH_WINDOW_S


def _agent_group_owned(frontend: str, pid: int) -> bool:
    """Whether the daemon advertises a private process group we may signal."""
    data = _read_json_nofollow(_heartbeat_file(frontend))
    if data is None:
        return False
    return (
        valid_pid(data.get("pid")) == pid
        and valid_pid(data.get("process_group")) == pid
    )


# Entry-point names a daemon's argv may carry (pyproject [project.scripts]
# plus the module form `python -m claude_on_the_fly.<frontend>`).
_DAEMON_ENTRY_NAMES = frozenset(
    {
        "claude-slack",
        "claude-telegram",
        "claude-cron",
        "claude-jobs",
        "claude-tui",
        "claude-watchdog",
        "cotf-brokerd",
    }
)
_DAEMON_MODULES = frozenset(
    {
        *_FRONTEND_MODULE.values(),
        "claude_on_the_fly.tui.app",
        "claude_on_the_fly.watchdog",
        "claude_on_the_fly.brokerd",
    }
)
_PYTHON_NAME = re.compile(r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?$")
# Interpreter flags that take a separate argument.
_PYTHON_ARG_FLAGS = frozenset({"-W", "-X", "--check-hash-based-pycs"})


def _process_argv(pid: int) -> list[str] | None:
    """Live argv of `pid` as a list, or None if unreadable/gone.

    Linux reads /proc/<pid>/cmdline, whose NUL separators keep argv
    boundaries exact -- a joined cmdline string cannot tell
    `python -m claude_on_the_fly.slack` from `echo claude_on_the_fly`
    or from an argument that merely contains the package name.
    Elsewhere `ps` command output is shlex-split, best-effort.
    """
    if valid_pid(pid) is None:
        return None
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None
        parts = [part.decode("utf-8", "replace") for part in raw.split(b"\0")]
        argv = [part for part in parts if part]
        return argv or None
    try:
        from claude_on_the_fly import brokerd

        cmdline = brokerd.pid_identity(pid).cmdline
    except Exception:
        return None
    try:
        return shlex.split(cmdline) or None
    except ValueError:
        return None


def _argv_is_daemon(argv: list[str], executable: str | None) -> bool:
    """Structural daemon check on argv + executable.

    Accepted shapes, and only these:
    - `<entry-point>` as argv0, with an executable that is a Python
      interpreter or the entry point itself (argv0 is spoofable via
      exec -a; the executable is not);
    - `<python> [flags] -m <known module> ...`;
    - `<python> [flags] <entry-point script> ...`.
    A `-c` payload, a bare mention of the package in an argument, or
    an entry name in a later position all refuse.
    """
    if not argv:
        return False
    argv0_name = Path(argv[0]).name
    exe_name = Path(executable).name if executable else ""
    if argv0_name in _DAEMON_ENTRY_NAMES:
        return bool(
            executable
            and (_PYTHON_NAME.match(exe_name) or exe_name in _DAEMON_ENTRY_NAMES)
        )
    if not _PYTHON_NAME.match(argv0_name):
        return False
    if executable and not _PYTHON_NAME.match(exe_name):
        return False
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg == "-m":
            return index + 1 < len(argv) and argv[index + 1] in _DAEMON_MODULES
        if arg == "-c" or arg.startswith("-c"):
            return False
        if arg in _PYTHON_ARG_FLAGS:
            index += 2
            continue
        if arg.startswith("-") and arg != "-":
            # Combined boolean flags (-uB, -OO, -Es...). A flag cluster
            # containing c/m is not boolean-only; refuse rather than
            # guess where its argument sits.
            if any(ch in arg[1:] for ch in "cm"):
                return False
            index += 1
            continue
        # First non-flag argument is the script path.
        return Path(arg).name in _DAEMON_ENTRY_NAMES
    return False


def _recorded_identity_matches(pid: int) -> bool:
    """Check any heartbeat naming `pid` against its recorded identity.

    A heartbeat that recorded (start_time, executable) must still
    match the live process; one that recorded neither (legacy) and
    the no-heartbeat case answer True here, leaving the structural
    argv check as the evidence.
    """
    for frontend in _FRONTEND_MODULE:
        data = _read_json_nofollow(_heartbeat_file(frontend))
        if data is None or valid_pid(data.get("pid")) != pid:
            continue
        return identity_matches(
            pid,
            data.get("process_start_time"),
            data.get("process_executable"),
        )
    return True


def _pid_is_daemon(pid: int) -> bool:
    """True when pid's identity verifies as one of this package's daemons.

    The heartbeat/pid files are the source of the pid, and anyone can
    write them; a stale file plus a reused pid would otherwise signal
    an innocent process. Verification is the tuple (pid, start_time,
    executable) against any heartbeat that recorded it, plus a
    structural argv parse -- never a substring search over a joined
    cmdline, which `echo claude_on_the_fly` or `python -c ...` would
    pass. Any failure to read the identity is a failure to verify,
    and unverified means do not signal.

    One provenance needs no cmdline: a pid in `_spawned` is a daemon this
    process itself started and still holds the handle for, so it cannot
    have been recycled under us (an exited one stays a zombie until
    reaped, and signalling a zombie is harmless). That covers the
    spawn-timeout kill, where the child may not have exec'd far enough
    for its cmdline to name the module yet, and a stop of our own daemon
    whose cmdline is momentarily unreadable. Merely being our child is
    not enough -- only the registry `spawn` writes counts.
    """
    if valid_pid(pid) is None:
        return False
    with _spawned_lock:
        if pid in _spawned:
            return True
    identity = process_identity(pid)
    argv = _process_argv(pid)
    if identity is None or argv is None:
        logger.warning("refusing to signal pid=%d: cannot verify its identity", pid)
        return False
    _pid, _start, executable = identity
    if not _recorded_identity_matches(pid):
        logger.warning(
            "refusing to signal pid=%d: start time/executable no longer "
            "match the heartbeat that named it (reused pid?)",
            pid,
        )
        return False
    if _argv_is_daemon(argv, executable):
        return True
    logger.warning(
        "refusing to signal pid=%d: argv %r is not a daemon invocation "
        "(stale pid file or reused pid?)",
        pid,
        argv[:4],
    )
    return False


def _signal_daemon(frontend: str, pid: int, sig: signal.Signals) -> bool:
    """Signal the daemon and its children when the daemon owns a process group.

    Identity first: the pid came from a file anyone can write, so it is
    verified against the live cmdline before any signal is sent. Returns
    whether a signal was delivered.
    """
    if not _pid_is_daemon(pid):
        logger.warning(
            "not signalling %s pid=%d with %s: identity check failed",
            frontend,
            pid,
            sig.name,
        )
        return False
    try:
        if _agent_group_owned(frontend, pid):
            os.killpg(pid, sig)
        else:
            # Older/external daemons do not prove that their group is private;
            # signaling a shared shell group could kill unrelated processes.
            os.kill(pid, sig)
    except OSError as exc:
        logger.warning("signal %s pid=%d failed: %s", sig.name, pid, exc)
        return False
    return True


def _sweep_agent_groups(frontend: str) -> None:
    """Reap detached agent groups recorded by a chat daemon."""
    _require_frontend(frontend)
    path = DATA_DIR / "state" / f"{frontend}.pids"
    if path.is_symlink() or not path.is_file():
        return
    try:
        from claude_on_the_fly.jobs.orphans import ProcessLedger

        ProcessLedger(path).sweep()
    except Exception:
        # Stopping the daemon must still complete if the optional recovery pass
        # cannot inspect a stale ledger.
        logger.exception("could not sweep detached agent groups for %s", frontend)


def _tail_file(path: Path, n_lines: int = 25) -> str:
    """Read the last n_lines of a file as a single string. Empty on read error."""
    from claude_on_the_fly.tui.render import tail_lines

    if path.is_symlink():
        return ""
    return "".join(tail_lines(path, n_lines))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingWork:
    """What stopping one daemon costs, as an outside reader can see it.

    `recoverable` is the whole point of showing this: a job re-runs, a cron
    command re-fires, and a chat turn is journaled to `state/<platform>.turns.json`
    before it runs, so it is replayed on the next start. An operator deciding
    whether to upgrade now needs work that comes back told apart from work that
    does not, rather than a single total.

    Chat turns counted as recoverable because `turns.take()` replays both a
    queued and a dispatched turn. Two narrow cases do not come back: a turn
    already replayed `MAX_REPLAYS` times is parked, and one older than the TTL
    is dropped. Neither is visible from the heartbeat this reads, and both mean
    something is already wrong, so they do not change what the modal should say
    about an ordinary upgrade.
    """

    frontend: str
    running: int
    queued: int
    recoverable: bool
    # False when the counts could not be read at all — a broker-backed job queue
    # this process cannot see. Reported rather than dropped: "I cannot tell" is
    # what the operator must weigh, and zeros would read as "nothing to lose".
    known: bool = True
    # How recoverable work comes back. Chat turns and jobs resume; a cron
    # command is cancelled. It runs again on the next start if its entry has
    # `catch_up`, else at its next scheduled time.
    comes_back: str = "resumes after the restart"

    @property
    def at_risk(self) -> int:
        """Units of work a stop destroys for good. Recoverable work is zero."""
        return 0 if self.recoverable else self.running + self.queued

    def describe(self) -> str:
        if not self.known:
            return f"{self.frontend}: pending work unknown (queue not readable here)"
        parts = []
        if self.running:
            parts.append(f"{self.running} running")
        if self.queued:
            parts.append(f"{self.queued} queued")
        fate = self.comes_back if self.recoverable else "lost, needs resending"
        return f"{self.frontend}: {', '.join(parts)} ({fate})"


def _heartbeat_extra(frontend: str) -> dict:
    """The daemon's self-reported extras, or {} if unreadable.

    Queued chat turns exist only in the daemon's memory, so the heartbeat is the
    one place anything outside the process can learn about them.
    """
    payload = _read_json_nofollow(_heartbeat_file(frontend))
    if payload is None:
        return {}
    extra = payload.get("extra")
    return extra if isinstance(extra, dict) else {}


def _count_list(extra: dict, key: str) -> int:
    value = extra.get(key)
    return len(value) if isinstance(value, list) else 0


def pending_work(frontend: str) -> PendingWork | None:
    """What `frontend` would lose or postpone if stopped now. None if nothing.

    Reads the heartbeat and the job maildir — never the daemon — so it answers
    before a signal is sent and answers for a daemon the caller does not own.
    """
    if not is_running(frontend):
        return None
    extra = _heartbeat_extra(frontend)
    if frontend in checks.CHAT_FRONTENDS:
        running = _count_list(extra, "running_jobs")
        queued = extra.get("queued_turns")
        return _pending_or_none(
            frontend,
            running,
            queued
            if isinstance(queued, int) and not isinstance(queued, bool) and queued >= 0
            else 0,
            recoverable=True,
        )
    if frontend == "cron":
        # A cancelled command re-fires on the next start (with `catch_up`) or
        # on its own schedule, and a job it already enqueued is durable. So
        # cron is only ever postponed, never lost.
        pending = _pending_or_none(
            frontend, _count_list(extra, "running_commands"), 0, recoverable=True
        )
        if pending is None:
            return None
        return replace(
            pending,
            comes_back="cancelled, runs again at its next scheduled time, or on start with catch_up",
        )
    # Imported per call, not bound at module level: `state` owns the queue-kind
    # check, and a module-level binding here would freeze whichever function
    # existed at import time — including past a test's or an operator tool's
    # redirection of it.
    from claude_on_the_fly.tui.state import jobs_queue_depth

    depth = jobs_queue_depth()
    if depth is None:
        # A broker-backed queue lives where this cannot look. Saying "nothing
        # pending" would be the lie the caller is stopping to avoid.
        return PendingWork(frontend, running=0, queued=0, recoverable=True, known=False)
    return _pending_or_none(frontend, depth.running, depth.new, recoverable=True)


def _pending_or_none(
    frontend: str, running: int, queued: int, *, recoverable: bool
) -> PendingWork | None:
    if not running and not queued:
        return None
    return PendingWork(frontend, running, queued, recoverable)


def all_pending_work() -> list[PendingWork]:
    """Pending work across every running daemon, in supervisable order."""
    found = (pending_work(name) for name in checks.SUPERVISABLE_FRONTENDS)
    return [item for item in found if item is not None]


def is_running(frontend: str) -> bool:
    """Whether a live daemon answers for this frontend.

    An exited child this process has not reaped reads as alive through
    `os.kill`, so this asks `_has_exited` instead. `resume` skips anything that
    reports running, and a zombie that reports running would keep a dead daemon
    down for good.
    """
    _require_frontend(frontend)
    pid = _resolve_pid(frontend)
    return pid is not None and not _has_exited(pid)


def read_pid(frontend: str) -> int | None:
    """Return the resolved pid (heartbeat-first), or None if no daemon known."""
    return _resolve_pid(frontend)


def spawn(
    frontend: str,
    *,
    env_file: Path | None = DEFAULT_ENV_FILE,
    env: Mapping[str, str] | None = None,
    popen_factory=subprocess.Popen,
    runner=subprocess.run,
    wait_for_heartbeat: bool = True,
    spawn_timeout_s: float = DEFAULT_SPAWN_TIMEOUT_S,
    preflighted: bool = False,
) -> int:
    """Start a detached daemon for `frontend`. Returns its pid.

    Blocks until the daemon writes its first heartbeat (or `spawn_timeout_s`
    elapses, in which case the child is killed and SpawnTimeout is raised).
    Set wait_for_heartbeat=False to skip the wait — only safe for tests.
    Set preflighted=True when the caller already ran the checks against this
    exact env, as `restart` does: the probes write to disk, so running them
    twice per restart is a visible side effect, not just wasted work.

    With `daemons.restart_command` set the daemon is started by that command
    rather than by this process, and the wait is for the heartbeat it produces.
    See `restart_command`.

    Raises:
        PreflightFailed: env checks failed.
        AlreadyRunning: a live daemon is already known.
        SpawnTimeout: daemon did not heartbeat in time.
        RestartCommandFailed: the configured restart command exited non-zero.
        DaemonDidNotComeBack: it finished, but nothing heartbeated after it.
        ValueError: unknown frontend name.
    """
    if frontend not in _FRONTEND_MODULE:
        raise ValueError(f"unknown frontend: {frontend!r}")

    existing = _resolve_pid(frontend)
    if existing is not None and not _has_exited(existing):
        raise AlreadyRunning(frontend, existing)

    resolved_env: dict[str, str] = dict(env) if env is not None else _load_env(env_file)
    # config.yaml is layered over the merged env for the checks only: migrated
    # settings live in the file, and a preflight that read the bare env would
    # refuse a daemon its own startup would accept (run_telegram checks
    # settings.environment()). The child itself gets the raw merged env and does
    # its own layering, so baking config values in here would make the daemon
    # log "legacy env var wins" warnings about values it never asked for.
    if not preflighted:
        _spawn_preflight(frontend, resolved_env)

    # A service manager owns this daemon, so it is the one to start it. Spawning
    # a child here instead would put the replacement outside that manager while
    # its unit read inactive. Every path that brings a frontend up comes through
    # here, so `start`, `restart` and `resume` are all covered by this one
    # branch.
    command = restart_command(frontend)
    if command is not None:
        return _start_via_command(
            frontend, command, timeout_s=spawn_timeout_s, runner=runner
        )

    stdout = _stdout_file(frontend)
    # 0600 + O_NOFOLLOW + fchmod: the capture backs the daemon's
    # stderr for its whole life, tracebacks and all, at a predictable
    # path a symlink could otherwise redirect.
    stdout_fd = os.open(
        stdout,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.fchmod(stdout_fd, 0o600)
    except OSError:
        os.close(stdout_fd)
        raise
    log_handle = os.fdopen(stdout_fd, "ab")
    try:
        proc = popen_factory(
            [sys.executable, "-m", _FRONTEND_MODULE[frontend]],
            start_new_session=True,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=resolved_env,
            close_fds=True,
            stdin=subprocess.DEVNULL,
        )
    finally:
        # The child inherits the fd via Popen; we can close ours.
        log_handle.close()

    with _spawned_lock:
        _spawned[proc.pid] = proc
    _write_pid(frontend, proc.pid)
    logger.info("spawned %s pid=%d", frontend, proc.pid)

    if wait_for_heartbeat:
        deadline = time.monotonic() + spawn_timeout_s
        while time.monotonic() < deadline:
            if _heartbeat_fresh(frontend, expected_pid=proc.pid):
                return proc.pid
            rc = proc.poll()
            if rc is not None:
                # Child died before heartbeating — surface the actual error.
                _remove_pid(frontend)
                raise SpawnTimeout(
                    frontend=frontend,
                    pid=proc.pid,
                    log_path=stdout,
                    log_tail=_tail_file(stdout, n_lines=25),
                    exited=True,
                    returncode=rc,
                )
            time.sleep(HEARTBEAT_POLL_INTERVAL_S)

        # Timed out without a heartbeat — child still running but unresponsive.
        _signal_daemon(frontend, proc.pid, signal.SIGTERM)
        _remove_pid(frontend)
        raise SpawnTimeout(
            frontend=frontend,
            pid=proc.pid,
            log_path=stdout,
            log_tail=_tail_file(stdout, n_lines=25),
            exited=False,
        )

    return proc.pid


def stop(frontend: str, *, grace_s: float = SAFE_GRACE_S) -> int:
    """Signal a daemon to exit. SIGTERM, wait up to grace_s, then SIGKILL.

    Returns the pid that was signalled. Cleans up the PID file on success.

    Raises NotRunning if no daemon found.
    """
    pid = _resolve_pid(frontend)
    if pid is None or _has_exited(pid):
        _remove_pid(frontend)
        _remove_heartbeat(frontend)
        raise NotRunning(f"{frontend} is not running")

    if not _pid_is_daemon(pid):
        # Identity unverified: the pid file may name a reused pid. Do not
        # wait, escalate, or clean up as if the daemon stopped. (A signal
        # that merely fails to deliver keeps the old escalate path.)
        raise RuntimeError(
            f"refusing to stop {frontend} pid={pid}: process identity "
            "could not be verified (stale pid file or reused pid?)"
        )
    _signal_daemon(frontend, pid, signal.SIGTERM)

    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if _has_exited(pid):
            _remove_pid(frontend)
            _remove_heartbeat(frontend)
            logger.info("%s pid=%d exited cleanly", frontend, pid)
            return pid
        time.sleep(KILL_POLL_INTERVAL_S)

    # Grace expired — escalate to SIGKILL.
    _signal_daemon(frontend, pid, signal.SIGKILL)
    _sweep_agent_groups(frontend)

    # Best-effort second wait so callers don't race on file cleanup.
    for _ in range(20):
        if _has_exited(pid):
            break
        time.sleep(KILL_POLL_INTERVAL_S)

    _remove_pid(frontend)
    _remove_heartbeat(frontend)
    logger.info("%s pid=%d force-killed", frontend, pid)
    return pid


def restart(
    frontend: str,
    *,
    env_file: Path | None = DEFAULT_ENV_FILE,
    env: Mapping[str, str] | None = None,
    grace_s: float = SAFE_GRACE_S,
    popen_factory=subprocess.Popen,
    wait_for_heartbeat: bool = True,
    spawn_timeout_s: float = DEFAULT_SPAWN_TIMEOUT_S,
) -> int:
    """Preflight the replacement, then stop (if running) and respawn."""
    if frontend not in _FRONTEND_MODULE:
        raise ValueError(f"unknown frontend: {frontend!r}")
    resolved_env = dict(env) if env is not None else _load_env(env_file)
    # Validate while the current daemon is still healthy. A bad config edit or
    # sandboxed parent should refuse the replacement without causing an outage.
    # This is the only preflight a restart runs; spawn is told it is done.
    _spawn_preflight(frontend, resolved_env)
    with contextlib.suppress(NotRunning):
        stop(frontend, grace_s=grace_s)
    # Remove stale heartbeat so spawn's wait_for_heartbeat checks a fresh write
    # rather than the one the old daemon wrote before exiting.
    with contextlib.suppress(FileNotFoundError):
        _heartbeat_file(frontend).unlink()
    return spawn(
        frontend,
        env_file=env_file,
        env=resolved_env,
        popen_factory=popen_factory,
        wait_for_heartbeat=wait_for_heartbeat,
        spawn_timeout_s=spawn_timeout_s,
        preflighted=True,
    )


# ---------------------------------------------------------------------------
# Bulk operations — stop_all / resume
# ---------------------------------------------------------------------------


def _write_last_running(frontends: list[str]) -> None:
    """Persist the list of just-stopped daemons so `resume` can restore them."""
    checked = [_require_frontend(name) for name in frontends]
    _write_private_atomic(_last_running_file(), json.dumps({"frontends": checked}))


def read_last_running() -> list[str]:
    """Read the last-running list, or [] if absent/corrupt."""
    data = _read_json_nofollow(_last_running_file())
    if data is None:
        return []
    fronts = data.get("frontends")
    if not isinstance(fronts, list):
        return []
    return [
        f for f in fronts if isinstance(f, str) and f in checks.SUPERVISABLE_FRONTENDS
    ]


def stop_all(*, grace_s: float = SAFE_GRACE_S) -> list[tuple[str, int]]:
    """Stop every currently-running daemon. Returns (frontend, pid) per stop.

    Concurrent, one worker per frontend. Stopping them in turn made the outage
    the *sum* of their shutdown times: four daemons that each take a second to
    exit kept the first one down for four. Concurrently it is the *max*, and a
    daemon that ignores its grace no longer delays the ones behind it.

    Results come back in `SUPERVISABLE_FRONTENDS` order either way, so what a
    caller prints does not depend on which daemon happened to exit first.
    Records the stopped daemons to the last_running file so `resume` can
    restore them.
    """
    running = [name for name in checks.SUPERVISABLE_FRONTENDS if is_running(name)]
    if not running:
        return []

    def stop_one(name: str) -> tuple[str, int | None]:
        try:
            return name, stop(name, grace_s=grace_s)
        except NotRunning:
            return name, None

    with ThreadPoolExecutor(max_workers=len(running)) as pool:
        results = list(pool.map(stop_one, running))

    stopped = [(name, pid) for name, pid in results if pid is not None]
    if stopped:
        _write_last_running([name for name, _ in stopped])
    return stopped


def resume(
    *,
    env_file: Path | None = DEFAULT_ENV_FILE,
    env: Mapping[str, str] | None = None,
    popen_factory=subprocess.Popen,
    runner=subprocess.run,
    wait_for_heartbeat: bool = True,
    spawn_timeout_s: float = DEFAULT_SPAWN_TIMEOUT_S,
) -> list[tuple[str, int | None, Exception | None]]:
    """Spawn every frontend recorded by the most recent stop_all().

    Concurrent, for the same reason `stop_all` is: each spawn blocks until its
    daemon writes a heartbeat, so starting them in turn makes the outage the
    sum of the startup times instead of the longest one.

    Skips daemons that are already running. Returns (frontend, pid, error)
    triples in the order they were recorded, where error is None on success and
    the raised exception otherwise. Per-frontend failures do not abort the rest.
    """
    recorded = read_last_running()
    if not recorded:
        return []

    def resume_one(name: str) -> tuple[str, int | None, Exception | None]:
        if is_running(name):
            return name, _resolve_pid(name), None
        try:
            pid = spawn(
                name,
                env_file=env_file,
                env=env,
                popen_factory=popen_factory,
                runner=runner,
                wait_for_heartbeat=wait_for_heartbeat,
                spawn_timeout_s=spawn_timeout_s,
            )
            return name, pid, None
        except Exception as exc:
            return name, None, exc

    with ThreadPoolExecutor(max_workers=len(recorded)) as pool:
        return list(pool.map(resume_one, recorded))
