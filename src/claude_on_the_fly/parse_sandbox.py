"""A one-shot sandbox for parsing untrusted files with an external tool.

The agent jail in `sandbox.py` answers a different question: an agent needs
its workspace, its toolchain and a brokered route out, so on Linux it starts
from `--ro-bind / /` and carves holes back out. A parser needs almost the
opposite contract. It is handed specific input files, it may write one output
directory, and everything else -- the rest of the filesystem, the network,
the daemon's environment -- is none of its business. Wrapping a parser in
the agent jail would leave every readable file on the host readable by the
code most likely to be exploited by a crafted input, so this module builds
its own, much smaller jail instead of reusing `sandbox.wrap`:

  * Linux: a bubblewrap mount namespace whose root is a fresh tmpfs. The
    only host paths mounted are the system runtime (`/usr` and friends,
    read-only), the executable's own prefix when it lives outside `/usr`
    (a venv, read-only), each input path (read-only) and the output
    directory (the single writable host path). `/tmp` and `$HOME` are
    private tmpfs/dir mounts, the environment is cleared and rebuilt from
    an allowlist, and the network, PID and IPC namespaces are unshared, so
    there is no route out and no host process to signal or inspect.
  * macOS: a generated seatbelt profile in the same shape -- deny by
    default, read the inputs and the system runtime, write only the output
    directory plus a private home/tmp, deny the network outright. This
    profile is shape-tested only; it has NOT been live-tested on a Mac.
    Treat the macOS branch as unverified until someone runs it there.

Fail-closed is the point. If the platform mechanism is missing or cannot
start a jail, `run_parse_sandbox` raises `ParseSandboxUnavailable` rather
than running the parser bare. The one escape hatch, `allow_unsandboxed`,
must be passed explicitly, defaults to False, and even then only applies
when no sandbox is available -- a working sandbox is never bypassed. The
fallback still enforces the timeout and output caps, and says so in the
result (`sandboxed=False`) and the log.

Resource limits are deliberately small and explicit: a wall-clock timeout
after which the whole process group is SIGKILLed (no graceful shutdown --
a parser that needs one is not parsing), and a per-stream cap on captured
stdout/stderr. Output past the cap is drained and discarded so the child
never blocks on a full pipe, and the truncation is reported rather than
silent. There is no cap on what the child writes into `output_dir`; a
caller that cares about disk should put it on a bounded filesystem.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = [
    "ParseSandboxResult",
    "ParseSandboxUnavailable",
    "build_bwrap_argv",
    "build_seatbelt_argv",
    "build_seatbelt_profile",
    "run_parse_sandbox",
]

# Where the private home/tmp live inside the Linux jail. Each is its own
# tmpfs mount, never a host path: nothing the parser writes there survives,
# and nothing of the operator's home or shared /tmp is mounted to be read.
# Their own mounts (rather than directories on the root or /tmp tmpfs) are
# what let the builder remount those parents read-only after the binds, so
# the ancestor directories bwrap creates for an input under /tmp stay
# unwritable and no shadow file can be planted beside the real input.
_PRIVATE_HOME = "/home/parse"
_PRIVATE_TMP = "/tmp/parse-tmp"

_DEFAULT_TIMEOUT = 60.0
_DEFAULT_MAX_OUTPUT_BYTES = 16 * 1024 * 1024

# System paths a dynamically linked tool needs before it can parse anything.
# Read-only, and `-try` because any one of them may legitimately be absent.
# /etc is deliberately NOT bound whole: it holds host configuration a parser
# has no use for. The handful of files named here are what the loader, TLS
# and libc actually open.
_SYSTEM_RO_BINDS = ("/usr",)
_SYSTEM_ETC_FILES = (
    "/etc/ld.so.cache",
    "/etc/ssl",
    "/etc/ca-certificates",
    "/etc/passwd",
    "/etc/group",
    "/etc/nsswitch.conf",
    "/etc/localtime",
)
# Merged-usr symlinks, recreated inside the jail when the host has them.
# When the host instead has real directories (a pre-merged-usr layout) they
# are bound read-only below, by the same check.
_SYSTEM_LINKS = (
    ("/bin", "usr/bin"),
    ("/lib", "usr/lib"),
    ("/lib64", "usr/lib64"),
    ("/sbin", "usr/sbin"),
)

# Output directories that must never become the one writable path. A caller
# passing one of these has made a mistake that would hand the parser the
# host; refusing is cheaper than auditing the result.
_FORBIDDEN_OUTPUTS = frozenset(
    {"/", "/usr", "/etc", "/bin", "/lib", "/lib64", "/sbin", "/home", "/root"}
)


class ParseSandboxUnavailable(RuntimeError):
    """No sandbox mechanism is available, and bare execution was not allowed."""


def _sensitive_roots() -> list[Path]:
    home = Path(os.path.realpath(Path.home()))
    roots = [
        home,
        home / ".ssh",
        home / ".gnupg",
        home / ".aws",
        home / ".claude",
        home / ".codex",
        home / ".claude-on-the-fly",
    ]
    try:
        from claude_on_the_fly.agent import DATA_DIR

        roots.append(Path(os.path.realpath(DATA_DIR)))
    except Exception:  # a broken import must not widen output
        pass
    return roots


def _validate_output_dir(output: Path) -> Path:
    """Refuse a writable output that is, contains, or sits inside a
    sensitive tree (DATA_DIR, ~/.ssh, credential/config homes).

    The output dir is the one writable host path; pointing it at DATA_DIR
    would hand the parser the daemon's state, and pointing it inside
    ~/.ssh would let it plant keys. An ancestor of a sensitive root is the
    same grant spelled wider.
    """
    resolved = Path(os.path.realpath(Path(output).expanduser()))
    if str(resolved) in _FORBIDDEN_OUTPUTS:
        raise ValueError(f"refusing to make {resolved} the writable output directory")
    for root in _sensitive_roots():
        if (
            resolved == root
            or resolved.is_relative_to(root)
            or root.is_relative_to(resolved)
        ):
            raise ValueError(
                f"refusing to make {resolved} the writable output "
                f"directory: it overlaps the sensitive path {root}"
            )
    return resolved


@dataclass(frozen=True)
class ParseSandboxResult:
    """What a parse run did. `returncode` is the child's, after any kill."""

    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    stdout_truncated: bool
    stderr_truncated: bool
    sandboxed: bool

    @property
    def output_truncated(self) -> bool:
        return self.stdout_truncated or self.stderr_truncated


def _platform() -> str:
    """Injectable seam, mirroring sandbox.py, so tests can drive each branch."""
    return sys.platform


def _validate_argv(argv: Sequence[str]) -> list[str]:
    argv = list(argv)
    if not argv or not argv[0]:
        raise ValueError("argv must name a program to run")
    for part in argv:
        if not isinstance(part, str) or "\0" in part:
            raise ValueError(f"argv entries must be strings without NUL: {part!r}")
    return argv


def _validate_env(env: Mapping[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (env or {}).items():
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise ValueError(f"invalid environment entry: {key!r}")
        out[key] = value
    return out


def _sandbox_env(
    caller_env: Mapping[str, str], *, home: str, tmpdir: str
) -> dict[str, str]:
    """The child's whole environment: an allowlist, not a filtered inherit.

    HOME and TMPDIR are forced after the caller's entries so a caller cannot
    point them back at the operator's real home or the shared /tmp.
    """
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }
    env.update(caller_env)
    env["HOME"] = home
    env["TMPDIR"] = tmpdir
    return env


def _runtime_paths(argv: Sequence[str]) -> list[Path]:
    """Host prefixes outside the system runtime that the executable needs.

    A tool installed in a venv (`/opt/venv/bin/parser`, or this project's own
    `.venv/bin/python`) cannot start from `/usr` alone: its interpreter,
    libraries or package tree live beside it. The prefix -- the parent of
    `bin/` -- is granted read-only, for the path as written and for its
    resolved target when the two differ (a venv python is usually a symlink
    into a uv-managed interpreter whose stdlib is elsewhere again).

    An executable not under a `bin/` grants only itself, never its parent
    directory: `~/parser` must not become a read grant on the home.
    Paths already under /usr need nothing; the system bind covers them.
    """
    program = argv[0]
    candidates: list[Path] = []
    if "/" in program:
        candidates.append(Path(os.path.abspath(program)))
    else:
        found = shutil.which(program)
        if found:
            candidates.append(Path(found))
    prefixes: list[Path] = []
    home = Path(os.path.realpath(Path.home()))
    for candidate in candidates:
        # Walk the symlink chain: uv's venv python points at a versioned symlink
        # directory, and seatbelt needs metadata on each target *as written*,
        # not only on the final realpath -- without it exec is denied.
        chain: list[Path] = [candidate]
        current = candidate
        while current.is_symlink():
            target = Path(os.readlink(current))
            if not target.is_absolute():
                target = current.parent / target
            if target in chain:
                break
            chain.append(target)
            current = target
        chain.append(Path(os.path.realpath(candidate)))
        for path in chain:
            if path.is_relative_to("/usr"):
                continue
            prefix = path.parent.parent if path.parent.name == "bin" else path
            # Never bind the whole home or ~/.local: `~/.local/bin/python`
            # has prefix ~/.local, whose share/ tree holds credentials and
            # other tools' state. Only the executable's own directory is
            # granted then; the resolved interpreter prefix (a uv venv and
            # the like) still binds as itself when it is a real prefix.
            if prefix in (home, home / ".local") or home.is_relative_to(prefix):
                prefix = path.parent
            if prefix != Path("/") and prefix not in prefixes:
                prefixes.append(prefix)
    return prefixes


def build_bwrap_argv(
    argv: Sequence[str],
    *,
    input_paths: Iterable[Path | str],
    output_dir: Path | str,
    env: Mapping[str, str] | None = None,
    bwrap: str = "bwrap",
    mount_proc: bool = True,
) -> list[str]:
    """The bubblewrap argv for one parse run. Pure apart from host layout
    checks (merged-usr symlinks, the executable's realpath).

    Mount order is the policy, as in sandbox_linux: the tmpfs root and the
    private /tmp come first, then the system runtime, then the inputs
    read-only, then the output directory as the only writable bind. An
    input under /tmp or $HOME still lands at its real path, because the
    bind creates its mount point inside the private tree -- and nothing
    else under those trees exists to be read.

    `mount_proc=False` leaves an empty /proc directory. It exists for
    containers whose masked /proc makes a fresh procfs mount fail with
    EPERM; `run_parse_sandbox` probes for that and degrades to it loudly
    rather than not jailing at all. An empty /proc leaks nothing; a bound
    host /proc would, so that is never the fallback.
    """
    argv = _validate_argv(argv)
    output = _validate_output_dir(Path(output_dir))
    args: list[str] = [
        bwrap,
        # As root (a container, CI) bwrap does not create a user namespace
        # on its own, and the netns loopback setup then fails outright;
        # measured in this project's dev container. `-try` keeps setuid
        # installs, where a userns may be refused, working as they do today.
        "--unshare-user-try",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--hostname",
        "parse-sandbox",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--tmpfs",
        "/",
        "--dev",
        "/dev",
    ]
    if mount_proc:
        args += ["--proc", "/proc"]
    else:
        args += ["--dir", "/proc"]
    args += [
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        _PRIVATE_TMP,
        "--tmpfs",
        _PRIVATE_HOME,
        "--tmpfs",
        "/run",
    ]
    for path in _SYSTEM_RO_BINDS:
        args += ["--ro-bind-try", path, path]
    for link, target in _SYSTEM_LINKS:
        if Path(link).is_symlink():
            args += ["--symlink", target, link]
        elif Path(link).exists():
            args += ["--ro-bind-try", link, link]
    for path in _SYSTEM_ETC_FILES:
        args += ["--ro-bind-try", path, path]
    for prefix in _runtime_paths(argv):
        args += ["--ro-bind-try", str(prefix), str(prefix)]
    for input_path in input_paths:
        path = str(Path(input_path))
        args += ["--ro-bind", path, path]
    args += ["--bind", str(output), str(output)]
    # Last, once every mount point exists: the tmpfs scaffolding goes
    # read-only. Without this the ancestor directories created for the
    # binds above stay writable, and a parser can plant a shadow file at
    # a sibling path of its input -- ephemeral, but indistinguishable
    # from the real thing to anything that reads it back in the same run.
    # The output bind, private home and private tmp are separate mounts
    # and stay writable through the non-recursive remount.
    args += ["--remount-ro", "/", "--remount-ro", "/tmp", "--remount-ro", "/run"]
    args += ["--clearenv"]
    child_env = _sandbox_env(
        _validate_env(env), home=_PRIVATE_HOME, tmpdir=_PRIVATE_TMP
    )
    for key in sorted(child_env):
        args += ["--setenv", key, child_env[key]]
    args += ["--chdir", str(output), "--", *argv]
    return args


def _sbpl_string(path: Path | str) -> str:
    """A path as an SBPL string literal."""
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_seatbelt_profile(
    *,
    input_paths: Iterable[Path | str],
    output_dir: Path | str,
    private_home: Path | str,
    private_tmp: Path | str,
    runtime_paths: Iterable[Path | str] = (),
) -> str:
    """The macOS seatbelt profile for one parse run.

    NOT live-tested on macOS -- there is no Mac in this project's test
    environment. The shape mirrors the vendored profiles in seatbelt/
    (deny by default, the process/mach essentials a real binary needs to
    start) narrowed to a parser's contract, and unit tests pin that shape.
    Verify on a Mac before trusting it as a boundary.

    SBPL is last-match-wins, so the network deny sits last: nothing above
    it can re-open egress by accident.
    """
    inputs = [Path(p) for p in input_paths]
    output = _validate_output_dir(Path(output_dir))
    lines = [
        ";; parse_sandbox: generated per run. Deny by default; read the",
        ";; inputs and the system runtime, write only the output directory",
        ";; and the private home/tmp, no network at all.",
        "(version 1)",
        "(deny default)",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow process-info* (target self))",
        "(allow signal (target self))",
        "(allow signal (target same-sandbox))",
        # Mach lookup allowlist, mirroring seatbelt/fs-deny-most.sb: a mach
        # service is a capability channel to a daemon outside the sandbox
        # (LaunchServices, the security server, the pasteboard), so
        # `(allow mach*)` would undo the parse jail. Only the lookup-only
        # infrastructure a CLI cannot start without is named.
        "(allow mach-lookup"
        ' (global-name "com.apple.system.opendirectoryd.libinfo")'
        ' (global-name "com.apple.system.opendirectoryd.membership")'
        ' (global-name "com.apple.system.DirectoryService.libinfo_v1")'
        ' (global-name "com.apple.bsd.dirhelper")'
        ' (global-name "com.apple.cfprefsd.agent")'
        ' (global-name "com.apple.system.logger")'
        ' (global-name "com.apple.logd")'
        ' (global-name "com.apple.diagnosticd")'
        ' (global-name "com.apple.trustd.agent")'
        ' (global-name "com.apple.SystemConfiguration.configd"))',
        "(allow sysctl-read)",
        "(allow ipc-posix-shm*)",
        "(allow ipc-posix-sem*)",
        "(allow iokit-open)",
        "(allow system-fsctl)",
        "(allow file-ioctl)",
        "(allow user-preference-read)",
        ";; System runtime, read-only by omission of any write allow. /etc is",
        ";; narrowed to the files the loader/TLS/libc actually open, as on",
        ";; Linux -- the whole tree holds host configuration a parser has",
        ";; no use for.",
        # The root directory itself: sandbox-exec aborts (SIGABRT) at exec
        # unless it can stat "/", even with every subtree below it granted.
        '(allow file-read* (literal "/") (subpath "/usr") (subpath "/bin")'
        ' (subpath "/sbin") (subpath "/System") (subpath "/Library/Apple")'
        ' (subpath "/dev")'
        ' (literal "/etc/localtime") (literal "/private/etc/localtime")'
        ' (literal "/etc/passwd") (literal "/private/etc/passwd")'
        ' (literal "/etc/group") (literal "/private/etc/group")'
        ' (subpath "/etc/ssl") (subpath "/private/etc/ssl"))',
    ]
    for prefix in runtime_paths:
        lines.append(f"(allow file-read* (subpath {_sbpl_string(prefix)}))")
        lines.append(
            f"(allow file-read-metadata (path-ancestors {_sbpl_string(prefix)}))"
        )
    for path in inputs:
        # literal and subpath together: the caller may name a file or a
        # directory, and subpath alone does not name the file itself.
        lines.append(
            f"(allow file-read* (literal {_sbpl_string(path)})"
            f" (subpath {_sbpl_string(path)}))"
        )
        lines.append(
            f"(allow file-read-metadata (path-ancestors {_sbpl_string(path)}))"
        )
    for writable in (output, Path(private_home), Path(private_tmp)):
        lines.append(
            f"(allow file-read* file-write* (literal {_sbpl_string(writable)})"
            f" (subpath {_sbpl_string(writable)}))"
        )
        lines.append(
            f"(allow file-read-metadata (path-ancestors {_sbpl_string(writable)}))"
        )
    lines.append("(deny network*)")
    return "\n".join(lines) + "\n"


def build_seatbelt_argv(
    argv: Sequence[str], *, profile_path: Path | str, sandbox_exec: str = "sandbox-exec"
) -> list[str]:
    """Wrap `argv` in sandbox-exec against a generated profile file."""
    return [sandbox_exec, "-f", str(profile_path), *_validate_argv(argv)]


# bwrap path -> whether a fresh procfs mount works, or None when bwrap
# cannot start a jail here at all. Probed once per process: the answer is a
# property of the host, and re-probing per parse would double every spawn.
_PROBE_CACHE: dict[str, bool | None] = {}


async def _probe_bwrap(bwrap: str) -> bool | None:
    """Can bwrap start this jail shape here, and with a real /proc?

    Returns True (procfs mounts), False (jail works, /proc must stay an
    empty directory), or None (no jail is possible). A bwrap that is merely
    present proves nothing -- unprivileged user namespaces may be off, an
    AppArmor policy may refuse the netlink setup, a container may mask
    /proc -- so availability is measured, not assumed from PATH.
    """
    if bwrap in _PROBE_CACHE:
        return _PROBE_CACHE[bwrap]
    true = shutil.which("true") or "/bin/true"
    result: bool | None = None
    last_stderr = ""
    for mount_proc in (True, False):
        probe = [
            bwrap,
            "--unshare-user-try",
            "--unshare-net",
            "--unshare-pid",
            "--unshare-ipc",
            "--cap-drop",
            "ALL",
            "--tmpfs",
            "/",
            "--dev",
            "/dev",
            *(["--proc", "/proc"] if mount_proc else ["--dir", "/proc"]),
            "--ro-bind-try",
            "/usr",
            "/usr",
            "--symlink",
            "usr/bin",
            "/bin",
            # Without the loader symlink every dynamic binary is ENOENT.
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--",
            true,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *probe,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        except (OSError, TimeoutError) as exc:
            last_stderr = str(exc)
            continue
        if proc.returncode == 0:
            result = mount_proc
            break
        last_stderr = stderr.decode(errors="replace").strip()
    if result is False:
        logger.warning(
            "parse_sandbox: bubblewrap cannot mount a fresh /proc here; "
            "parsing with an empty /proc instead"
        )
    elif result is None:
        logger.warning(
            "parse_sandbox: bubblewrap cannot start a jail here: %s",
            last_stderr[:300],
        )
    _PROBE_CACHE[bwrap] = result
    return result


def _resolve_inputs(input_paths: Iterable[Path | str], output: Path) -> list[Path]:
    """Inputs resolved, deduplicated, and checked against the output dir.

    Resolution is part of the contract: the path inside the jail is the
    resolved path, so a caller naming an input through a symlink should
    pass the resolved name to the parser too. Overlap with the output
    directory is refused in both directions -- an output inside a
    read-only input would be a writable hole in it, and an input inside
    the writable output could be modified by the parser it feeds.
    """
    resolved: list[Path] = []
    for raw in input_paths:
        path = Path(os.path.realpath(Path(raw).expanduser()))
        if path == Path("/"):
            raise ValueError("input_paths must not name the filesystem root")
        if not path.exists():
            raise FileNotFoundError(f"input path does not exist: {raw}")
        if path == output or path.is_relative_to(output) or output.is_relative_to(path):
            raise ValueError(
                f"input path {path} overlaps the output directory {output}"
            )
        if any(path.is_relative_to(kept) for kept in resolved):
            continue
        resolved = [kept for kept in resolved if not kept.is_relative_to(path)]
        resolved.append(path)
    return resolved


async def _read_capped(stream: asyncio.StreamReader, cap: int) -> tuple[bytes, bool]:
    """Read to EOF, keeping the first `cap` bytes and draining the rest."""
    kept = bytearray()
    truncated = False
    while chunk := await stream.read(65536):
        room = cap - len(kept)
        if room > 0:
            kept += chunk[:room]
        if len(chunk) > room:
            truncated = True
    return bytes(kept), truncated


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the child's whole process group, falling back to the child."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
        return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


async def _run_capped(
    full_argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    max_output_bytes: int,
    sandboxed: bool,
    stdin_bytes: bytes | None = None,
) -> ParseSandboxResult:
    proc = await asyncio.create_subprocess_exec(
        *full_argv,
        stdin=asyncio.subprocess.PIPE
        if stdin_bytes is not None
        else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    feed_task: asyncio.Task[None] | None = None
    stdin = proc.stdin
    if stdin_bytes is not None and stdin is not None:

        async def _feed() -> None:
            try:
                stdin.write(stdin_bytes)
                await stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    stdin.close()

        feed_task = asyncio.create_task(_feed())
    assert proc.stdout is not None and proc.stderr is not None
    readers = [
        asyncio.create_task(_read_capped(proc.stdout, max_output_bytes)),
        asyncio.create_task(_read_capped(proc.stderr, max_output_bytes)),
    ]
    timed_out = False
    try:
        # Poll returncode rather than awaiting proc.wait(): asyncio's wait
        # also waits for the pipes to close, so a grandchild holding stdout
        # would keep this "waiting for exit" until the full timeout even
        # though the parser itself exited.
        deadline = time.monotonic() + timeout
        while proc.returncode is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            await asyncio.sleep(min(0.05, remaining))
    except TimeoutError:
        timed_out = True
        logger.warning(
            "parse_sandbox: %s exceeded %.3fs; killing its process group",
            Path(full_argv[0]).name,
            timeout,
        )
        _kill_group(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.CancelledError:
        _kill_group(proc)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
        for reader in readers:
            reader.cancel()
        raise
    # The main process exiting does not close the pipes when a grandchild
    # inherited them: gathering the readers unbounded hangs past the
    # timeout on a parser that forks a daemon and exits. Give the readers a
    # short grace, then kill the group (the grandchild is in it) and take
    # whatever arrived, marked truncated.
    # asyncio.wait, not wait_for(gather): wait_for cancels the readers on
    # timeout, losing output that arrived before the kill.
    _done, pending = await asyncio.wait(readers, timeout=2.0)
    if pending:
        logger.warning(
            "parse_sandbox: %s exited but its output pipes stayed open "
            "(a grandchild holds them); killing its process group",
            Path(full_argv[0]).name,
        )
        _kill_group(proc)
        _done, pending = await asyncio.wait(readers, timeout=2.0)
        if pending:
            for reader in pending:
                reader.cancel()
    results = [
        reader.result() if reader.done() and not reader.cancelled() else (b"", True)
        for reader in readers
    ]
    (stdout, stdout_truncated), (stderr, stderr_truncated) = results
    if pending:
        stdout_truncated = stderr_truncated = True
    if feed_task is not None and not feed_task.done():
        feed_task.cancel()
    return ParseSandboxResult(
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        sandboxed=sandboxed,
    )


async def run_parse_sandbox(
    argv: Sequence[str],
    *,
    input_paths: Iterable[Path | str] = (),
    output_dir: Path | str,
    timeout: float = _DEFAULT_TIMEOUT,
    max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
    env: Mapping[str, str] | None = None,
    allow_unsandboxed: bool = False,
    stdin_bytes: bytes | None = None,
) -> ParseSandboxResult:
    """Run `argv` as a parser over `input_paths`, writing only `output_dir`.

    The parser sees each input at its resolved host path, read-only, runs
    with `output_dir` as its working directory, a private HOME/TMPDIR and a
    cleared environment (plus `env`, which cannot override HOME/TMPDIR),
    and has no network. `timeout` is wall-clock seconds before the process
    group is killed; `max_output_bytes` caps each of stdout and stderr.

    Raises ParseSandboxUnavailable when no sandbox mechanism can run here
    and `allow_unsandboxed` is False (the default). With it True, and only
    then, the parser runs bare -- timeout and output caps still apply, the
    filesystem and network are wide open, and the result says so.
    """
    argv = _validate_argv(argv)
    caller_env = _validate_env(env)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"timeout must be a positive number of seconds: {timeout!r}")
    if isinstance(max_output_bytes, bool) or max_output_bytes < 0:
        raise ValueError(f"max_output_bytes must be >= 0: {max_output_bytes!r}")

    output = _validate_output_dir(Path(output_dir))
    output.mkdir(parents=True, exist_ok=True)
    inputs = _resolve_inputs(input_paths, output)

    platform = _platform()
    if platform.startswith("linux"):
        bwrap = shutil.which("bwrap")
        mount_proc = await _probe_bwrap(bwrap) if bwrap else None
        if bwrap and mount_proc is not None:
            full_argv = build_bwrap_argv(
                argv,
                input_paths=inputs,
                output_dir=output,
                env=caller_env,
                bwrap=bwrap,
                mount_proc=mount_proc,
            )
            # bwrap itself gets a minimal env; --clearenv rebuilds the
            # child's from the allowlist in the argv.
            return await _run_capped(
                full_argv,
                cwd=output,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                timeout=timeout,
                max_output_bytes=max_output_bytes,
                sandboxed=True,
                stdin_bytes=stdin_bytes,
            )
        unavailable = (
            "bubblewrap is not installed"
            if not bwrap
            else "bubblewrap cannot start a jail on this host"
        )
    elif platform == "darwin":
        sandbox_exec = shutil.which("sandbox-exec")
        if sandbox_exec:
            # Private home/tmp and the profile live in a temp dir that is
            # removed with the run; only output_dir persists.
            with tempfile.TemporaryDirectory(prefix="cotf-parse-") as scratch:
                scratch_path = Path(os.path.realpath(scratch))
                private_home = scratch_path / "home"
                private_tmp = scratch_path / "tmp"
                private_home.mkdir()
                private_tmp.mkdir()
                profile_path = scratch_path / "parse.sb"
                profile_path.write_text(
                    build_seatbelt_profile(
                        input_paths=inputs,
                        output_dir=output,
                        private_home=private_home,
                        private_tmp=private_tmp,
                        runtime_paths=_runtime_paths(argv),
                    )
                )
                return await _run_capped(
                    build_seatbelt_argv(
                        argv, profile_path=profile_path, sandbox_exec=sandbox_exec
                    ),
                    cwd=output,
                    env=_sandbox_env(
                        caller_env,
                        home=str(private_home),
                        tmpdir=str(private_tmp),
                    ),
                    timeout=timeout,
                    max_output_bytes=max_output_bytes,
                    sandboxed=True,
                    stdin_bytes=stdin_bytes,
                )
        unavailable = "sandbox-exec was not found"
    else:
        unavailable = f"no parse sandbox mechanism for platform {platform!r}"

    if not allow_unsandboxed:
        raise ParseSandboxUnavailable(
            f"refusing to run the parser unsandboxed: {unavailable}. "
            "Install the platform mechanism, or pass allow_unsandboxed=True "
            "to accept a bare run explicitly."
        )
    logger.warning(
        "parse_sandbox: running %s UNSANDBOXED (%s); filesystem and network "
        "are unrestricted, only timeout and output caps apply",
        Path(argv[0]).name,
        unavailable,
    )
    return await _run_capped(
        argv,
        cwd=output,
        env=_sandbox_env(
            caller_env,
            home=str(Path.home()),
            tmpdir=tempfile.gettempdir(),
        ),
        timeout=timeout,
        max_output_bytes=max_output_bytes,
        sandboxed=False,
        stdin_bytes=stdin_bytes,
    )
