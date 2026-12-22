"""Linux half of `sandbox.mode: jail`, built on bubblewrap.

The macOS jail is a seatbelt profile: rules layered over the real filesystem, so
a denied path still exists and the denial arrives as EPERM. bubblewrap works the
other way round. It builds a *mount namespace*, so a denied path is simply not
there, and the failure arrives as ENOENT for a read or EROFS for a write. Three
consequences run through this module and the code that consumes it:

  * The contract is expressed as mounts, not rules. `--ro-bind / /` makes the
    whole filesystem readable and nothing writable; every write grant is a mount
    that overrides it, and every write deny is a read-only mount laid back over
    an already-writable area. Order is significant, which SBPL's last-match-wins
    also is, so the two profiles read similarly even though the mechanism differs.
  * There is no regex or glob. Seatbelt can deny `~/.codex/*.sqlite(-wal|-shm)?`
    in one rule; a mount namespace cannot express a pattern at all. Where a
    pattern is unavoidable the caller passes concrete paths it resolved itself.
  * A deny needs something to mount. `(deny file-write* (literal ~/.mcp.json))`
    on macOS also stops the file being *created*; a read-only bind cannot be made
    over a path that does not exist. `placeholders` closes that gap, and without
    it an absent-then-created file would be a silent parity hole.

Policy (which paths) lives in sandbox.py beside the seatbelt profile selection.
This module is mechanism only: it turns path lists into argv and knows nothing
about credentials, brokers, or settings. That split keeps it a pure function,
which is what lets both platforms' branches be tested on either OS.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import secrets
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger(__name__)

# Linux-only flag; the attribute does not exist on other platforms. This module
# must stay importable on macOS for the tests that exercise its pure helpers,
# so resolve it here instead of touching `os.O_PATH` at import time.
_O_PATH: int = getattr(os, "O_PATH", 0)

# Spawned inside the namespace to bring up the loopback listeners before the
# agent starts. Named rather than imported: this module must stay importable on
# macOS, where the relay is never used.
_RELAY_MODULE = "claude_on_the_fly.netns_relay"

# First argument when this module is run as the in-jail launcher
# (`python -m claude_on_the_fly.sandbox_linux --taint-noexec --harden ...`).
# A flag rather than a subcommand word so a stray manual run without it
# refuses instead of guessing. The launcher now runs on *every* Linux jail,
# tainted or not: it is where the seccomp filter, the rlimits and the final
# capability drop live, none of which bubblewrap's argv can express (its
# `--seccomp` wants an inherited fd the spawn sites do not pass, and its
# `--cap-drop` is documented "when running as privileged user" -- measured
# rootless, the bounding set survives it whole). The flag keeps its taint
# name because the noexec remount is still its first job when taint paths
# are passed; `--harden` names the always-on half.
_LAUNCHER_FLAG = "--taint-noexec"
_HARDEN_FLAG = "--harden"

# tmpfs ceilings. A tmpfs is RAM: an uncapped private /tmp is a memory-
# exhaustion channel for a jailed turn, and the opaque tmpfs mounts over
# $HOME / the data dir are remounted read-only but still writable during
# setup. /tmp keeps room for a toolchain extract; /run and the opaque
# mounts hold only mount points and relay sockets.
_TMP_TMPFS_SIZE = 4 * 1024**3
_RUN_TMPFS_SIZE = 64 * 1024**2
_OPAQUE_TMPFS_SIZE = 64 * 1024**2

# Where the relay's unix sockets are mounted inside the namespace. A tmpfs is
# mounted here first: /run is read-only under `--ro-bind / /`, and bwrap cannot
# create a mount point inside a read-only parent.
SOCKET_DIR = "/run/cotf"

# The namespaces a strict jail unshares on top of the mount and network ones.
# Without --unshare-pid the fresh /proc below still lists every host process --
# cmdlines included, which is where a prompt or a token passed as an argument
# sits -- and the agent can signal the daemon and every other thread's turn.
# ipc and uts close the SysV queue / shared-memory and hostname surfaces the
# same way. cgroup roots the agent's view of /sys/fs/cgroup at its own cgroup
# instead of the host tree.
#
# Deliberately no `-try` spelling anywhere in this tuple. `--unshare-cgroup-try`
# (and its siblings) skip the namespace silently when the kernel or the bwrap
# build cannot provide it, which is exactly the degrade this boundary must not
# do quietly: a jail that claims a namespace it did not get reads as success in
# every log. The plain flags make bwrap exit non-zero naming the flag it could
# not honour, so an unsupported host fails the spawn loudly and the operator
# either fixes the host or turns `sandbox.strict_namespaces` off deliberately
# (where doctor warns; that warning is not this module's to emit). Callers must
# not catch that failure and retry without these flags -- that retry is the
# silent degrade spelled differently.
STRICT_NAMESPACE_FLAGS = (
    "--unshare-pid",
    "--unshare-ipc",
    "--unshare-uts",
    "--unshare-cgroup",
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def strict_namespaces_enabled() -> bool:
    """Whether `sandbox.strict_namespaces` is on. Default on.

    Read through `settings.get` under its environment name, like every other
    migrated setting, so the YAML key and the legacy variable resolve the same
    way. `jail_argv` itself stays pure and takes the answer as an argument;
    this is the one place the setting is read, for the caller in sandbox.py
    to pass in.

    An unrecognised value keeps strict on and says so, rather than reading as
    off: a typo in the one setting that widens the jail must not widen it.
    """
    from claude_on_the_fly import settings

    raw = settings.get("COTF_SANDBOX_STRICT_NAMESPACES").strip().lower()
    if raw in _FALSY:
        return False
    if raw and raw not in _TRUTHY:
        logger.error(
            "sandbox: COTF_SANDBOX_STRICT_NAMESPACES=%r is not a boolean; "
            "keeping strict namespaces on. Set sandbox.strict_namespaces to "
            "true or false.",
            raw,
        )
    return True


# Run inside the probe jail. It does what the launcher does with the retained
# capabilities: remount a bind noexec (CAP_SYS_ADMIN), then drop CAP_SYS_ADMIN
# from the bounding set (CAP_SETPCAP). Flag values match _MS_* and
# _PR_CAPBSET_DROP below; CAP_SYS_ADMIN is capability 21.
_MOUNT_PROBE = """
import ctypes, os, sys
libc = ctypes.CDLL(None, use_errno=True)
flags = 4096 | 32 | 8 | 2 | 4
if libc.mount(None, os.fsencode(sys.argv[1]), None, ctypes.c_ulong(flags), None):
    sys.exit("remount: " + os.strerror(ctypes.get_errno()))
if libc.prctl(24, 21, 0, 0, 0):
    sys.exit("bounding drop: " + os.strerror(ctypes.get_errno()))
"""


@functools.cache
def mount_capability_usable() -> bool:
    """Whether a capability retained inside bubblewrap works on this host.

    The taint noexec path keeps CAP_SYS_ADMIN for the launcher's remount and
    CAP_SETPCAP for its bounding-set drop. Ubuntu 24.04 and later ship the
    AppArmor profile `bwrap-userns-restrict`, which confines unprivileged bwrap
    with `deny capability`. The capabilities still read as held in
    /proc/self/status, so only using them answers. Where they do not work, the
    remount fails and the bounding set keeps CAP_SYS_ADMIN, so the launcher
    refuses every tainted turn. Measured on Ubuntu with Linux 7.0 on 2026-12-19.

    False means the caller asks for no CAP_SYS_ADMIN and the launcher applies
    the Landlock execute deny instead. Cached: one bwrap spawn per process, and
    a change to the host policy takes a restart.
    """
    with tempfile.TemporaryDirectory(prefix="cotf-capprobe-") as point:
        argv = [
            "bwrap",
            "--ro-bind",
            "/",
            "/",
            "--bind",
            point,
            point,
            "--unshare-net",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "CAP_SETPCAP",
            "--cap-add",
            "CAP_SYS_ADMIN",
            "--",
            sys.executable,
            "-I",
            "-c",
            _MOUNT_PROBE,
            point,
        ]
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            reason = f"the probe could not run: {exc}"
        else:
            if result.returncode == 0:
                return True
            reason = result.stderr.strip()[-300:] or f"exit {result.returncode}"
    logger.warning(
        "sandbox: capabilities inside bubblewrap do not work on this host (%s). "
        "Tainted paths get the Landlock execute deny instead of a noexec "
        "remount. Ubuntu's AppArmor profile bwrap-userns-restrict causes this; "
        "see docs/how-to/enable-sandboxing.md.",
        reason,
    )
    return False


class Placeholders(NamedTuple):
    """Inert stand-ins mounted over write-denied paths that do not exist.

    Three of them because the stand-in still has to parse as whatever the reader
    expects. Measured the hard way: a single `{}` placeholder used for every file
    made codex exit with "Error loading config.toml: invalid key-value pair" the
    moment it was mounted over an absent config.toml. An empty file is valid TOML,
    valid Markdown and valid YAML; only JSON needs the empty object.
    """

    empty: Path
    json: Path
    directory: Path
    unreadable: Path

    def for_path(self, target: Path, *, directory: bool = False) -> Path:
        """The stand-in for `target`. Whether a missing one should be a directory
        comes from the caller, because the name cannot say: `.vscode` is a
        directory and `.bashrc` is a file, and neither has a suffix. Deciding it
        from the suffix made every extension-less deny a directory, so a jailed
        turn left a directory called `.bashrc` in the operator's workspace and a
        directory at `.git/config`, which makes `git init` there fail outright.
        """
        if directory:
            return self.directory
        return self.json if target.suffix == ".json" else self.empty


def _publish_placeholder(
    dest: Path, content: bytes, mode: int, *, replace_wrong: bool = False
) -> bool:
    """Publish `content` at `dest` atomically. Whether this call created it.

    Written to a unique temp in the same directory and hard-linked into
    place: a concurrent loser either finds nothing or the complete
    file, never the empty intermediate the old create-then-write left
    visible -- which the loser then mounted as an empty `.mcp.json` or
    a readable mask. The mode is set on the temp before linking, so
    `unreadable` is never briefly readable either.

    An existing file is left alone unless `replace_wrong` and its size
    or mode is not the placeholder's (a truncated leftover from before
    atomic publish, repaired by rename so readers still see a complete
    file either way).
    """
    for _attempt in range(3):
        staging = dest.with_name(
            f".cotf-placeholder-{os.getpid()}-{secrets.token_hex(6)}"
        )
        try:
            fd = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fchmod(handle.fileno(), mode)
            try:
                os.link(staging, dest)
                return True
            except FileExistsError:
                if not replace_wrong:
                    return False
                try:
                    info = dest.lstat()
                except FileNotFoundError:
                    continue
                # Repair only a truncated leftover or a mask left
                # readable; anything else is the operator's file and
                # prepare stays idempotent over it.
                if stat.S_ISREG(info.st_mode) and not (
                    info.st_size < len(content)
                    or (mode == 0 and stat.S_IMODE(info.st_mode) != 0)
                ):
                    return False
                os.replace(staging, dest)
                return True
        finally:
            with contextlib.suppress(OSError):
                staging.unlink()
    raise OSError(f"sandbox: could not publish placeholder {dest}")


def prepare_placeholders(root: Path) -> Placeholders:
    """Create the stand-ins. Idempotent.

    Deliberately outside the sandbox's write set: they are mounted read-only, but
    a writable source would still be a way to hand the agent a shared file under a
    name it does not control.
    """
    root.mkdir(parents=True, exist_ok=True)
    empty, empty_json, directory = root / "empty", root / "empty.json", root / "empty.d"
    unreadable = root / "unreadable"
    _publish_placeholder(empty, b"", 0o644, replace_wrong=True)
    _publish_placeholder(empty_json, b"{}\n", 0o644, replace_wrong=True)
    # Mode 000, so a read of anything masked with it fails with EACCES rather
    # than succeeding and returning nothing. "You may read it, it is simply
    # blank" is not the promise; the macOS side refuses outright and this has
    # to as well. It also makes a masked socket un-connectable, since it is no
    # longer a socket.
    _publish_placeholder(unreadable, b"", 0o000, replace_wrong=True)
    directory.mkdir(exist_ok=True)
    return Placeholders(empty, empty_json, directory, unreadable)


# Mount kinds, in the order they must apply to a *single* path. Only used to
# break ties between two grants at the same depth; depth itself does the real
# ordering work below.
#
# _NOEXEC sorts first at its depth on purpose. It is a bind of the tainted
# path over itself, present only so the launcher has a mount point to
# remount noexec (see jail_argv). At the same path, an opaque tmpfs or a
# mask must land *over* it -- bind-self over either would re-expose a tree
# the policy hid -- and a read/write grant landing over it is equally fine,
# because the launcher remounts whatever mount ends up on top at that path.
# Depth still dominates: a grant deeper than the taint root mounts after
# the bind-self and stays visible, and the launcher's recursive remount
# takes its exec flag away with the parent's.
_NOEXEC, _OPAQUE, _READ_ONLY, _READ_WRITE, _WRITE_DENIED, _MASKED = range(6)


def _mounts(
    opaque: Iterable[Path | str],
    read_only: Iterable[Path | str],
    read_write: Iterable[Path | str],
    write_denied: Iterable[Path | str],
    masked: Iterable[Path | str],
    *,
    placeholders: Placeholders,
    deny_dirs: frozenset[str],
    noexec: Iterable[Path | str] = (),
    bind_map: Mapping[Path, Path] | None = None,
) -> list[tuple[int, int, list[str]]]:
    """Every mount tagged with its path depth, for ordering by `sorted`.

    Mount order decides the policy, and getting it from the caller's list order
    is a trap: a read grant on a parent silently re-exposes an opaque child.
    Without ordering, granting `extra_paths: /home/me` would also have re-exposed
    the deeper data dir holding this daemon's tokens, with nothing in the argv
    looking wrong.

    Sorting by depth settles it. A parent is always mounted before its children,
    so a deeper rule always wins over a shallower one whichever way it points: an
    opaque data dir still hides a `.env` beneath a granted home, and a granted
    `memory/` still surfaces beneath an opaque data dir. The caller can pass its
    lists in any order and get the same jail. What depth does NOT do is override a
    grant aimed at an opaque path itself -- `extra_paths: $HOME` does re-expose
    `$HOME`, exactly as it does on macOS, where the extras rule sits after the
    home deny and last-match-wins.
    """
    out: list[tuple[int, int, list[str]]] = []
    groups = (
        (_NOEXEC, noexec),
        (_OPAQUE, opaque),
        (_READ_ONLY, read_only),
        (_READ_WRITE, read_write),
        (_WRITE_DENIED, write_denied),
        (_MASKED, masked),
    )
    for rank, paths in groups:
        for path in paths:
            target = Path(path)
            out.append(
                (
                    len(target.parts),
                    rank,
                    _mount_args(rank, target, placeholders, deny_dirs),
                )
            )
    # A bind whose source is not its destination (the per-session
    # ~/.claude.json copy): ranked with the read-write grants and ordered
    # by the *destination's* depth, so a write deny or mask deeper than
    # the destination still lands over it, and the opaque $HOME tmpfs
    # shallower than it still lands under it.
    for destination, source in (bind_map or {}).items():
        target = Path(destination)
        out.append(
            (
                len(target.parts),
                _READ_WRITE,
                ["--bind", str(source), str(target)],
            )
        )
    return out


def _mount_args(
    rank: int, target: Path, placeholders: Placeholders, deny_dirs: frozenset[str]
) -> list[str]:
    """The bwrap flags for one mount.

    `-try` on the grants because a grant for a path that is not there is a
    harmless no-op, and requiring every optional tool's directory to exist would
    make the jail fail on a machine that simply has not run that tool yet. Never
    `-try` on a deny: an absent path there gets a placeholder instead, so the
    deny holds whether or not the file exists yet.
    """
    if rank == _NOEXEC:
        # Bind the tainted path over itself so it is a mount point the
        # launcher can remount noexec; bwrap has no per-bind noexec flag
        # (only --remount-ro), and a remount needs a mount point, not a
        # subdirectory of someone else's mount. Always read-write here:
        # the launcher's remount re-applies read-only where the policy
        # says so, before anything untrusted runs. Never `-try`: the
        # caller filters to paths that exist and are visible, and a
        # bind that cannot be made must fail the spawn, not drop the
        # exec deny silently.
        return ["--bind", str(target), str(target)]
    if rank == _OPAQUE:
        return ["--size", str(_OPAQUE_TMPFS_SIZE), "--tmpfs", str(target)]
    if rank == _READ_ONLY:
        return ["--ro-bind-try", str(target), str(target)]
    if rank == _READ_WRITE:
        return ["--bind-try", str(target), str(target)]
    # An existing path is bound over itself, which keeps its contents readable
    # while refusing writes. An absent one gets the placeholder, so `.mcp.json`
    # cannot be *created* either: the macOS rule denies the write to a literal
    # path whether or not anything is there yet.
    if rank == _MASKED:
        # Source and target kinds have to match: bwrap refuses to mount a
        # directory over a file with "Can't mkdir ...: Not a directory", which is
        # how the ssh-agent socket first broke every jail in this suite. So a
        # directory target gets the empty directory, and everything else -- plain
        # file or socket -- gets the mode-000 file, which denies the read and
        # stops the socket being a socket.
        source = placeholders.directory if target.is_dir() else placeholders.unreadable
        return ["--ro-bind", str(source), str(target)]
    source = (
        target
        if target.exists()
        else placeholders.for_path(target, directory=str(target) in deny_dirs)
    )
    return ["--ro-bind", str(source), str(target)]


def ensure_write_deny_targets(
    write_denied: Iterable[Path | str],
    placeholders: Placeholders,
    directories: Iterable[Path | str] = (),
) -> list[Path]:
    """Materialise any write-denied path that does not exist yet. Returns what it made.

    A read-only bind needs something to mount over, and bwrap creates a missing
    mount point *in the parent it was given*. For a workspace that is a
    read-write bind of a real directory, that means the file lands on the host
    and stays there after the namespace goes away. Doing it here instead makes
    that deliberate and loggable rather than a surprise artifact of a mount.

    Not doing it at all is the one option that is actually unsafe. Without a
    target, an absent `.mcp.json` is simply creatable, and MCP config decides
    which tool servers later runs load: the same "instructions that outlive the
    session" problem the codex write grants exist to close. A visible inert `{}`
    in the workspace is the smaller cost, and it is one an operator can see.

    A symlinked parent (or a dangling symlink at the target itself)
    refuses the whole materialisation: creating through it would write
    the placeholder wherever the link points -- a planted
    `ws/.vscode -> ~/.config` turns the deny placeholder into a write
    outside the workspace by the daemon itself -- and skipping it
    would leave bwrap to create the mount point through the same link.
    Refusing the spawn is the only outcome that neither writes outside
    nor drops the deny silently; the operator removes the link.
    """
    deny_dirs = {str(Path(p)) for p in directories}
    created: list[Path] = []
    for path in write_denied:
        target = Path(path)
        if target.exists() and not target.is_symlink():
            continue
        for component in (*reversed(target.parents), target):
            if str(component) in ("/", ".", ""):
                continue
            if component.is_symlink():
                raise ValueError(
                    f"sandbox: write-deny target {target} traverses the "
                    f"symlink {component}; refusing to materialise a "
                    "placeholder through it. Remove the symlink so the "
                    "write deny can be mounted."
                )
        if target.exists():
            continue
        source = placeholders.for_path(target, directory=str(target) in deny_dirs)
        # Parent chain component-wise, verifying each existing
        # component is a real directory: mkdir(parents=True) follows
        # a symlink planted at a missing component after the check
        # above, carrying the placeholder write outside the tree.
        parent = Path(target.anchor) if target.is_absolute() else Path(".")
        for part in target.parent.parts:
            if part in (target.anchor, "/", ".", ""):
                continue
            parent = parent / part
            try:
                parent.mkdir()
            except FileExistsError:
                if parent.is_symlink() or not parent.is_dir():
                    raise ValueError(
                        f"sandbox: write-deny target {target} traverses "
                        f"the non-directory {parent}; refusing to "
                        "materialise a placeholder through it."
                    ) from None
        if source.is_dir():
            try:
                target.mkdir()
            except FileExistsError:
                # exist_ok would follow a planted symlink to a
                # directory; only a real directory is acceptable.
                if target.is_symlink() or not target.is_dir():
                    raise ValueError(
                        f"sandbox: write-deny target {target} was "
                        "replaced during materialisation; refusing."
                    ) from None
        else:
            # Published by temp+link, so a concurrent wrap of this
            # workspace finds either nothing or the complete placeholder
            # -- never the empty file the old create-then-write exposed
            # between the two steps, which it then mounted as-is. The
            # temp name is unique and the link does not follow a symlink
            # planted at the target: link onto an existing name fails,
            # and a link there is a swap, refused below.
            made = _publish_placeholder(target, source.read_bytes(), 0o644)
            if not made:
                if target.is_symlink() or not target.is_file():
                    raise ValueError(
                        f"sandbox: write-deny target {target} was "
                        "replaced during materialisation; refusing."
                    )
                continue
        created.append(target)
    if created:
        logger.info(
            "sandbox: created %d placeholder(s) so the write deny has something to "
            "mount over: %s",
            len(created),
            [str(p) for p in created],
        )
    return created


# One grant path's identity: (lstat identity, link target, resolved
# identity). None when absent. See snapshot_grant_identities.
GrantIdentity = tuple[tuple[int, int, int], str | None, tuple[int, int] | None] | None


def grant_identity(path: Path | str) -> GrantIdentity:
    """The inode identity of one grant path, or None when absent.

    lstat identity (device, inode, file type) plus, for a symlink,
    its target string and the resolved target's (device, inode):
    swapping a granted directory for a link to ~/.ssh changes all
    three, and repointing an existing link changes the last two.
    """
    target = Path(path)
    try:
        info = target.lstat()
    except OSError:
        return None
    link_target: str | None = None
    resolved: tuple[int, int] | None = None
    if stat.S_ISLNK(info.st_mode):
        try:
            link_target = os.readlink(target)
        except OSError:
            link_target = ""
        try:
            followed = target.stat()
            resolved = (followed.st_dev, followed.st_ino)
        except OSError:
            resolved = None
    return (
        (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)),
        link_target,
        resolved,
    )


def snapshot_grant_identities(
    paths: Iterable[Path | str],
) -> dict[str, GrantIdentity]:
    """Pin every grant path's identity before the jail argv is built.

    Grant computation stats the world (masked-if-exists, protected
    entries, extra-path refusals) and bwrap resolves the same path
    strings again at mount time. Between the two, a concurrent or
    lingering turn can swap a granted path for a symlink and have
    the mount land on its target. The snapshot is taken after grant
    computation; `verify_grant_identities` re-stats after the argv
    is built, immediately before the caller spawns, and any change
    refuses the spawn. (Bind-fd would close the remaining
    wrap-to-exec window, but bwrap's --bind-fd needs inherited fds
    the spawn sites do not pass; identity revalidation is the
    narrowing available at this layer.)
    """
    return {str(Path(path)): grant_identity(path) for path in paths}


def verify_grant_identities(
    snapshot: Mapping[str, GrantIdentity],
    *,
    may_appear: Iterable[Path | str] = (),
) -> list[str]:
    """Grant paths whose identity changed since the snapshot.

    `may_appear` names paths that were absent at snapshot time and
    are materialised by the wrap itself (write-deny placeholders):
    absent -> present is accepted for those only, and only as a
    real file/directory, never a symlink. Every other change --
    present -> absent, absent -> present, inode/type/link/resolved
    change -- is reported.
    """
    allowed = {str(Path(path)) for path in may_appear}
    changed: list[str] = []
    for path, before in snapshot.items():
        after = grant_identity(path)
        if after == before:
            continue
        if (
            before is None
            and after is not None
            and path in allowed
            and after[1] is None
        ):
            continue
        changed.append(path)
    return changed


def jail_argv(
    argv: list[str],
    *,
    opaque: Iterable[Path | str],
    read_only: Iterable[Path | str],
    read_write: Iterable[Path | str],
    write_denied: Iterable[Path | str],
    masked: Iterable[Path | str],
    sockets: Mapping[int, Path | str],
    placeholders: Placeholders,
    write_denied_dirs: Iterable[Path | str] = (),
    links: Mapping[Path, str] | None = None,
    bind_map: Mapping[Path, Path] | None = None,
    noexec: Mapping[Path, bool] | None = None,
    bwrap: str = "bwrap",
    python: str | None = None,
    strict_namespaces: bool = True,
    mount_capability: bool = True,
) -> list[str]:
    """Wrap `argv` in a bubblewrap jail. Pure: no environment or settings reads.

    The mount order *is* the policy, because later mounts win. The fixed prefix
    goes first:

      1. `--ro-bind / /` — everything readable, nothing writable. Matches
         fs-deny-most.sb's "reads outside _HOME stay allowed" so the toolchain
         still starts.
      2. `--proc` / `--dev` — a namespace needs its own; binding the host's
         /proc in is both wrong and a leak.

    Then every path rule, ordered by depth rather than by argument order (see
    `_mounts` for why that matters):

      * `opaque` — tmpfs, making the path vanish. `$HOME` and the data dir go
        here; it is the mount-namespace spelling of
        `(deny file-read* (subpath _HOME))`.
      * `read_only` — re-granted readable, still not writable.
      * `read_write` — the write allowlist.
      * `write_denied` — read-only laid back over a writable area. The only way
        to express `(deny file-write* ...)` inside an allowed one, e.g.
        `.git/hooks` within a writable workspace. `write_denied_dirs` names the
        subset that are directories, which the path cannot say for itself.
      * `masked` — unreadable outright, for a path that a coarser grant would
        otherwise expose. `--ro-bind / /` reaches every unix socket on the
        machine, and a mount namespace has no pattern matching, so both the
        forwarded ssh-agent and a `.env` sitting under a granted subtree need
        naming individually.

    `links` maps a symlink's path to its target, recreated with `--symlink`
    after the mounts and before the read-only remount. A link under an opaque
    `$HOME` does not exist inside the jail, and bwrap refuses to bind onto a
    link, so recreating it is the only way to keep a path that runs through one.

    `noexec` maps tainted paths to whether the policy leaves them writable.
    bubblewrap has no per-bind noexec flag -- `--remount-ro` is the only
    remount it offers, its tmpfs mounts are exec-allowed (nosuid/nodev
    only), and binding tainted content over a tmpfs re-enables exec because
    the bind mount carries the source mount's flags. So each tainted path
    is bound over itself to make it a mount point, and the first process
    inside is a launcher (`_noexec_launcher`) that remounts those mounts
    `noexec,nosuid,nodev` (plus `ro` where the value is False), drops every
    capability, and only then execs the agent. `--cap-add CAP_SYS_ADMIN`
    is what lets the launcher remount; bwrap retains exactly that cap in
    the sandbox process, rootless included (uid 0 inside the user
    namespace), and the launcher drops it before the agent starts, so the
    agent cannot remount the exec flag back. If the remount is refused
    anyway -- a bwrap build that does not retain the cap -- the launcher
    falls back to a Landlock execute deny and refuses the spawn outright
    if that is unavailable too. The caller passes only paths that exist
    and are visible under the grants above; a tainted path the jail hides
    behind an opaque or masked mount needs no exec deny, and binding it
    back in would re-expose it. Reading and (where granted) writing
    tainted content keep working; only execve (and executable mmap) of
    it is refused, which is the seatbelt `(deny process-exec ...)`
    counterpart. Copying tainted bytes to an untainted path and running
    the copy is outside what either platform's path rule can see; the
    broker's digest check is the layer that catches that.

    Last come the relay sockets and the namespace flags. Those sit on `/run`,
    which no path rule touches, so they need no part in the depth ordering.
    bwrap parses every option before it sets anything up, so their position at
    the tail changes nothing about the mounts above them -- including the
    `--proc /proc` in the prefix, which is a fresh procfs for the pid
    namespace `strict_namespaces` creates, not a bind of the host's.

    `strict_namespaces` defaults on and the caller passes the operator's
    setting (`strict_namespaces_enabled`) explicitly. On, the agent gets its
    own pid/ipc/uts/cgroup namespaces (see STRICT_NAMESPACE_FLAGS for why
    there is no `-try` fallback). Two consequences the caller inherits: the
    first process inside -- the relay launcher when there are sockets, the
    agent itself when there are not -- is the namespace init, so orphaned
    descendants reparent to it and a pid the agent reports for itself is a
    namespace pid, not a host pid; and the daemon's group SIGKILL still
    reaches it, because a pid namespace does not move a process out of its
    host process group.
    """
    python = python or sys.executable
    args: list[str] = [
        bwrap,
        "--ro-bind",
        "/",
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        # /run is the Linux answer to jail.sb's keychain deny. libsecret,
        # gnome-keyring and kwallet are all reached over the D-Bus session bus,
        # whose socket lives in $XDG_RUNTIME_DIR under /run/user/<uid>; a tmpfs
        # here takes the bus away and the credential stores with it.
        #
        # It is also the only writable parent available for the relay's socket
        # directory. Under `--ro-bind / /` everything is read-only, and bwrap
        # cannot create a mount point inside a read-only parent ("Can't mkdir
        # /run/cotf: Read-only file system"), so the socket dir has to sit on a
        # filesystem this profile made itself.
        "--size",
        str(_RUN_TMPFS_SIZE),
        "--tmpfs",
        "/run",
        # Private /tmp. The host's /tmp used to be bound read-write (via the
        # TMPDIR grant), which handed a jailed turn every unix socket living
        # there -- the operator's tmux server socket above all, a full command
        # channel to every hosted session, plus other users' agent sockets
        # and predictable-path temp files to race. A fresh tmpfs keeps /tmp
        # writable scratch (toolchains require it) while containing nothing
        # of the host's. Deeper grants under /tmp (a workspace there) still
        # bind over it by depth; a grant of /tmp itself is dropped below.
        "--size",
        str(_TMP_TMPFS_SIZE),
        "--tmpfs",
        "/tmp",
        # Without this a killed daemon leaves the agent running with no parent
        # to reap it, holding the workspace and the relay sockets open.
        "--die-with-parent",
        # Unconditional. Rootless, the agent is uid 0 inside its user
        # namespace and bubblewrap otherwise leaves it the full capability
        # set over that namespace; as real root it leaves the host set.
        # `--cap-drop` alone is not the whole fix -- measured rootless, the
        # bounding set survives it -- so the in-jail launcher drops every
        # set (bounding included) before exec'ing the agent. Dropping the
        # bounding set needs CAP_SETPCAP effective, so exactly that one
        # capability is retained for the launcher; it is gone, verified,
        # before the agent or the relay starts. The taint path re-adds
        # CAP_SYS_ADMIN after this for the launcher's remount.
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CAP_SETPCAP",
    ]
    opaque = list(opaque)

    # No grant may re-expose the host /tmp over the private tmpfs above, and
    # an opaque /tmp would remount the private one read-only. Deeper paths
    # under /tmp are unaffected: a workspace there binds over the tmpfs.
    def _is_host_tmp(path: Path | str) -> bool:
        return str(Path(path)) in ("/tmp", "/private/tmp", "/")

    for label, paths in (("read-only", read_only), ("read-write", read_write)):
        kept = []
        for path in paths:
            if _is_host_tmp(path):
                logger.error(
                    "sandbox: dropping %s grant of %s; /tmp inside the jail "
                    "is a private tmpfs so host sockets there (tmux) stay "
                    "unreachable",
                    label,
                    path,
                )
            else:
                kept.append(path)
        if label == "read-only":
            read_only = kept
        else:
            read_write = kept
    opaque = [
        path for path in opaque if str(Path(path)) not in ("/tmp", "/private/tmp")
    ]
    noexec_paths = sorted(
        ((Path(path), writable) for path, writable in (noexec or {}).items()),
        key=lambda item: item[0].parts,
    )
    for _depth, _rank, mount in sorted(
        _mounts(
            opaque,
            read_only,
            read_write,
            write_denied,
            masked,
            placeholders=placeholders,
            deny_dirs=frozenset(str(Path(p)) for p in write_denied_dirs),
            noexec=[path for path, _writable in noexec_paths],
            bind_map=bind_map,
        )
    ):
        args += mount
    # A tmpfs is writable, so hiding $HOME behind one would leave every path
    # under it writable -- ephemerally, into a throwaway filesystem the host
    # never sees, but *successfully*. That breaks the contract in the direction
    # that matters least for data and most for the agent: it is told the write
    # worked, having been told writes outside its workspace fail.
    #
    # This has to be a trailing pass. Remounting read-only straight after the
    # tmpfs makes the path a read-only parent, and bwrap then cannot create the
    # mount points for the workspace and memory grants beneath it ("Can't mkdir
    # parents ... Read-only file system"). Verified both orderings on the target
    # kernel: only last works, and the deeper grants stay writable through it
    # because each is its own mount rather than part of the tmpfs.
    # Sorted for the same reason the mounts are: the caller's list order must not
    # reach the argv, or the same contract emits two different jails and the
    # difference is invisible in review.
    # After the mounts, which create a link's parents; before the remount, which
    # would make them read-only. bwrap accepts a link that already exists with
    # the same target, so one under a visible parent such as merged-usr `/bin`
    # costs nothing (measured on the target kernel).
    for path, target in sorted((links or {}).items(), key=lambda kv: Path(kv[0]).parts):
        args += ["--symlink", target, str(path)]
    for path in sorted(opaque, key=lambda p: Path(p).parts):
        args += ["--remount-ro", str(path)]
    inner = list(argv)
    if sockets:
        # A plain dir on the /run tmpfs made above, not another tmpfs: the
        # sockets are bound in individually, so there is no directory for the
        # agent to write into.
        args += ["--dir", SOCKET_DIR]
        mapping: list[str] = []
        for port, host_socket in sorted(sockets.items()):
            args += ["--bind", str(host_socket), socket_path(port)]
            mapping += ["--map", f"{port}={socket_path(port)}"]
        # The agent runs *under* the relay launcher rather than beside it: the
        # namespace's loopback listeners have to exist before the agent's first
        # call, and nothing outside the namespace can create them.
        inner = [python, "-m", _RELAY_MODULE, *mapping, "--", *inner]
    # Exactly one capability, for exactly one job: the launcher's
    # remount. The unconditional `--cap-drop ALL` in the prefix is
    # processed first, so this re-adds only CAP_SYS_ADMIN. The
    # launcher drops it (and the bounding set) before exec'ing
    # `inner`, relay included, so nothing the agent can reach holds
    # CAP_SYS_ADMIN over this mount namespace. Not on a host where
    # capabilities inside bwrap do not work (`mount_capability_usable`):
    # there the remount fails anyway, and the launcher cannot drop
    # CAP_SYS_ADMIN from the bounding set, so it would refuse the turn.
    if noexec_paths and mount_capability:
        args += ["--cap-add", "CAP_SYS_ADMIN"]
    # The launcher always runs, tainted or not: seccomp (hardlink and
    # namespace/mount/keyring syscalls), rlimits, and the final capability
    # drop are installed there because bubblewrap's argv cannot express
    # them from these spawn sites (see _LAUNCHER_FLAG). It wraps the relay
    # too, so nothing inside the namespace starts unfiltered; the relay's
    # socket/bind/listen work is untouched by the filter.
    launcher = [
        python,
        "-m",
        "claude_on_the_fly.sandbox_linux",
        _LAUNCHER_FLAG,
        _HARDEN_FLAG,
    ]
    if noexec_paths and not mount_capability:
        launcher.append("--force-landlock")
    for path, writable in noexec_paths:
        launcher += ["--noexec-rw" if writable else "--noexec-ro", str(path)]
    inner = [*launcher, "--", *inner]
    # Egress: a fresh network stack with no route anywhere. Verified on the
    # target kernel -- lo comes up on its own (so the agent's own dev servers and
    # tests still work), the host's loopback services are refused, and the
    # internet is unreachable. The relay sockets bound above are the only way
    # out, which makes the egress proxy unbypassable rather than merely default.
    args += ["--unshare-net"]
    if strict_namespaces:
        args += STRICT_NAMESPACE_FLAGS
    args += ["--", *inner]
    return args


def socket_path(port: int) -> str:
    """Where the relay socket for `port` appears inside the namespace."""
    return f"{SOCKET_DIR}/{port}.sock"


# -- the in-jail noexec launcher --------------------------------------------
#
# Runs as the first process inside the jail, only when `noexec` paths were
# passed. It remounts each tainted mount noexec, drops every capability
# (including the CAP_SYS_ADMIN bwrap retained for this), and execs the
# real inner argv. It must never exec the agent with the exec deny
# unapplied: every failure path exits 126 with the reason on stderr,
# which is the spawn failing loudly rather than a jail claiming a
# boundary it did not build.
#
# The mount remount is the primary mechanism because it is exactly
# noexec: reads and writes are untouched, new files created in the
# workspace root still execute, and a venv outside the taint root is
# unaffected. Landlock is the fallback for a host where the remount is
# refused (a bwrap build that does not retain the cap for an
# unprivileged user). Landlock is an allowlist, so denying execute on a
# subtree means granting it on every sibling subtree along the taint
# path; the visible cost is that a *new* file created directly in an
# ancestor directory of a taint root (the workspace root, say) has no
# grant and will not execute under the fallback. Existing tools and
# venvs, being sibling subtrees, keep working. The fallback says so on
# stderr when it is used, so the difference is never silent.

_MS_RDONLY = 1
_MS_NOSUID = 2
_MS_NODEV = 4
_MS_NOEXEC = 8
_MS_REMOUNT = 32
_MS_BIND = 4096

_PR_CAPBSET_DROP = 24
_PR_SET_NO_NEW_PRIVS = 38
_PR_CAP_AMBIENT = 47
_PR_CAP_AMBIENT_CLEAR_ALL = 4

# Landlock syscall numbers are asm-generic: the same on x86_64, aarch64
# and the other architectures a Linux jail plausibly runs on.
_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_CREATE_RULESET_VERSION = 1
_LANDLOCK_RULE_PATH_BENEATH = 1
_LANDLOCK_ACCESS_FS_EXECUTE = 1 << 0


def _libc():
    import ctypes

    return ctypes.CDLL(None, use_errno=True)


def _mount_points() -> dict[str, bool]:
    """Mount point -> writable, from /proc/self/mountinfo.

    The launcher needs every mount at or under a taint root, not just
    the root mount: a grant bind-mounted inside a cloned tree is its own
    vfsmount with its own exec flag, and remounting only the parent
    would leave it executable. Recursive remount is not the answer
    either -- it would clear read-only on a write-denied submount
    (`.git/hooks` inside the clone) while adding noexec. So each mount
    is remounted individually, preserving its own ro/rw.
    """
    import re

    mounts: dict[str, bool] = {}
    with open("/proc/self/mountinfo", encoding="utf-8") as handle:
        for line in handle:
            fields = line.split()
            if len(fields) < 6:
                continue
            # mountinfo octal-escapes space, tab, newline and backslash
            # in path fields.
            point = re.sub(
                r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4]
            )
            mounts[point] = "rw" in fields[5].split(",")
    return mounts


def _remount_noexec(paths: list[tuple[str, bool]]) -> list[str]:
    """Remount every mount at/under each taint root noexec. Failures listed."""
    import ctypes
    import os

    failures: list[str] = []
    try:
        mounts = _mount_points()
    except OSError as exc:
        return [f"cannot read /proc/self/mountinfo: {exc}"]
    libc = _libc()
    for root, writable in paths:
        targets = sorted(
            (
                point
                for point in mounts
                if point == root or point.startswith(root.rstrip("/") + "/")
            ),
            key=lambda point: (len(Path(point).parts), point),
        )
        if root not in mounts:
            failures.append(f"{root} is not a mount point inside the jail")
            continue
        for point in targets:
            # The root mount takes the policy's writability (the
            # bind-self bwrap made is read-write even where the policy
            # is read-only); submounts keep their own.
            keep_writable = writable if point == root else mounts[point]
            flags = (
                _MS_BIND
                | _MS_REMOUNT
                | _MS_NOEXEC
                | _MS_NOSUID
                | _MS_NODEV
                | (0 if keep_writable else _MS_RDONLY)
            )
            result = libc.mount(
                None, os.fsencode(point), None, ctypes.c_ulong(flags), None
            )
            if result != 0:
                errno = ctypes.get_errno()
                failures.append(
                    f"remount noexec {point}: {os.strerror(errno)} (errno {errno})"
                )
                continue
            # Verify, do not assume: a remount that reports success but
            # leaves the flag clear is the silent-degrade shape this
            # boundary exists to avoid.
            try:
                flag = os.statvfs(point).f_flag
            except OSError as exc:
                failures.append(f"statvfs {point} after remount: {exc}")
                continue
            if not flag & _MS_NOEXEC:
                failures.append(f"{point} still exec-allowed after remount")
            elif not keep_writable and not flag & _MS_RDONLY:
                failures.append(f"{point} still writable after read-only remount")
    return failures


def _landlock_deny_execute(paths: list[tuple[str, bool]]) -> str | None:
    """Deny execute on the taint roots via Landlock. Error string or None.

    Grants LANDLOCK_ACCESS_FS_EXECUTE on every sibling subtree along
    each taint path and handles no other access, so reads, writes and
    directory listing are exactly as the mount policy left them.
    """
    import ctypes
    import os

    libc = _libc()
    abi = libc.syscall(
        _SYS_LANDLOCK_CREATE_RULESET, None, 0, _LANDLOCK_CREATE_RULESET_VERSION
    )
    if abi < 1:
        errno = ctypes.get_errno()
        return (
            "landlock unavailable "
            f"({os.strerror(errno)}, errno {errno}); kernel 5.13+ with "
            "landlock enabled is required for the fallback"
        )

    class RulesetAttr(ctypes.Structure):
        _fields_ = [("handled_access_fs", ctypes.c_uint64)]

    class PathBeneathAttr(ctypes.Structure):
        _fields_ = [
            ("allowed_access", ctypes.c_uint64),
            ("parent_fd", ctypes.c_int32),
        ]

    attr = RulesetAttr(handled_access_fs=_LANDLOCK_ACCESS_FS_EXECUTE)
    ruleset_fd = libc.syscall(
        _SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(attr), ctypes.sizeof(attr), 0
    )
    if ruleset_fd < 0:
        errno = ctypes.get_errno()
        return f"landlock_create_ruleset: {os.strerror(errno)} (errno {errno})"
    try:
        tainted = {root for root, _writable in paths}
        ancestors: set[str] = set()
        for root in tainted:
            ancestors.update(str(parent) for parent in Path(root).parents)
        # Walk only the ancestor chain: every child of an ancestor that
        # is neither tainted nor itself an ancestor is a sibling subtree
        # and gets the execute grant. Everything not under an ancestor
        # is reached through a granted top-level sibling.
        granted: set[str] = set()
        for ancestor in sorted(ancestors, key=lambda p: (len(Path(p).parts), p)):
            try:
                children = sorted(os.listdir(ancestor))
            except OSError:
                # Unlistable ancestor: nothing under it can be granted,
                # so execute there is denied. Fail-safe direction; the
                # mount policy already decided what is readable.
                continue
            for name in children:
                child = str(Path(ancestor) / name)
                if child in tainted or child in ancestors or child in granted:
                    continue
                granted.add(child)
                try:
                    # O_NOFOLLOW is load-bearing: a sibling symlink that
                    # points at an ancestor (pytest-current -> the
                    # running test tree is the measured case) or at the
                    # taint root itself would otherwise grant execute
                    # on that inode, and Landlock's union semantics
                    # would re-allow the whole tainted subtree. A rule
                    # on the link itself grants nothing reachable, and
                    # the link's real target, if it is outside the
                    # taint chain, is already covered by the sibling
                    # grant on the subtree that contains it.
                    fd = os.open(child, _O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
                except OSError:
                    # Broken symlink, vanished entry, unopenable socket:
                    # nothing executable is reachable through it by
                    # this name, and denying is the safe direction.
                    continue
                try:
                    rule = PathBeneathAttr(
                        allowed_access=_LANDLOCK_ACCESS_FS_EXECUTE, parent_fd=fd
                    )
                    result = libc.syscall(
                        _SYS_LANDLOCK_ADD_RULE,
                        ruleset_fd,
                        _LANDLOCK_RULE_PATH_BENEATH,
                        ctypes.byref(rule),
                        0,
                    )
                    if result != 0:
                        errno = ctypes.get_errno()
                        return (
                            f"landlock_add_rule {child}: "
                            f"{os.strerror(errno)} (errno {errno})"
                        )
                finally:
                    os.close(fd)
        if libc.syscall(_SYS_LANDLOCK_RESTRICT_SELF, ruleset_fd, 0) != 0:
            errno = ctypes.get_errno()
            return f"landlock_restrict_self: {os.strerror(errno)} (errno {errno})"
        return None
    finally:
        os.close(ruleset_fd)


def _drop_capabilities() -> str | None:
    """Drop every capability set. Error string or None.

    The agent must not hold CAP_SYS_ADMIN over its own mount namespace,
    or the noexec remount is one mount(2) away from undone. The bounding
    set is dropped cap by cap so file capabilities cannot re-grant on
    exec (no_new_privs, set by the caller, already blocks that path;
    the bounding drop makes it structural rather than modal), ambient
    is cleared, and permitted/effective go via capset.

    Order is load-bearing and was measured wrong: PR_CAPBSET_DROP needs
    CAP_SETPCAP in the *effective* set, so capset first -- clearing
    effective -- made every bounding drop fail with EPERM, silently,
    because the loop ignored the return. The agent then ran with an
    empty effective set but a full bounding set, one file-capability
    exec away from the lot (no_new_privs was the only thing holding).
    `jail_argv` retains CAP_SETPCAP for the launcher for exactly this,
    and the result is verified against /proc rather than assumed.
    """
    import ctypes
    import os

    libc = _libc()
    for cap in range(64):
        # EINVAL past the kernel's last capability is expected; EPERM is
        # the missing-CAP_SETPCAP shape and is caught by the verify below
        # rather than per cap, because a bounding set that started empty
        # also answers EPERM-shaped failures on some kernels.
        libc.prctl(_PR_CAPBSET_DROP, cap, 0, 0, 0)
    libc.prctl(_PR_CAP_AMBIENT, _PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0)

    class CapHeader(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int32)]

    class CapData(ctypes.Structure):
        _fields_ = [
            ("effective", ctypes.c_uint32),
            ("permitted", ctypes.c_uint32),
            ("inheritable", ctypes.c_uint32),
        ]

    header = CapHeader(version=0x20080522, pid=0)  # _LINUX_CAPABILITY_VERSION_3
    data = (CapData * 2)()
    if libc.capset(ctypes.byref(header), ctypes.byref(data)) != 0:
        errno = ctypes.get_errno()
        return f"capset: {os.strerror(errno)} (errno {errno})"
    try:
        status = Path("/proc/self/status").read_text()
    except OSError as exc:
        return f"cannot verify capability drop: {exc}"
    return _capability_status_error(status)


# CAP_SETPCAP is bit 8. Rootless bwrap creates a user namespace, and
# PR_CAPBSET_DROP checks capable(CAP_SETPCAP) against the initial user
# namespace, so the drop loop fails EPERM on every cap there. bwrap's
# `--cap-drop ALL` already removed every bounding capability except the
# CAP_SETPCAP this launcher asked to keep, and that one capability alone grants
# nothing once permitted, effective, inheritable and ambient are empty and
# no_new_privs is set. Accept that exact residue; refuse anything else.
_CAP_SETPCAP_MASK = 1 << 8


def _capability_status_error(status: str) -> str | None:
    for line in status.splitlines():
        name, separator, raw = line.partition(":")
        if separator == "" or name not in (
            "CapInh",
            "CapPrm",
            "CapEff",
            "CapBnd",
            "CapAmb",
        ):
            continue
        bits = int(raw.strip(), 16)
        if bits == 0:
            continue
        if name == "CapBnd" and bits == _CAP_SETPCAP_MASK:
            continue
        return f"{name} is not empty after the drop ({line})"
    return None


# -- seccomp: the hardlink and namespace-escape syscalls ---------------------
#
# A mount namespace / seatbelt deny is a *path* policy, and a hardlink is a
# second name for the same inode: `ln ~/.ssh/id_rsa workspace/x` (where the
# source is readable through some grant) or linking a write-denied file
# into a writable tree gives the agent a name no path rule was written
# against. Blocking link/linkat outright is the conservative close: tools
# that hardlink for speed (git clone --local, pnpm's store) fall back to
# copying on EPERM, which is slower and correct.
#
# The rest of the list is the namespace/mount/keyring escape surface a
# jailed agent has no legitimate use for: creating or joining namespaces,
# mounting, the kernel keyring (a credential store reachable without any
# filesystem path), module loading, reboot, time setting, bpf, and
# open_by_handle_at (a name-free open that bypasses path policy where the
# capability for it is held). Deliberately NOT blocked, because a coding
# agent legitimately uses them and each is already bounded by the
# namespace: ptrace of its own children (debuggers), perf_event_open
# (profilers), io_uring (runtimes probe it and fall back; blocking setup
# is a bigger compatibility bet than this list makes), clone/unshare's
# thread half (clone itself), and process_vm_* (same-uid only, and the
# pid namespace already scopes who that is).
#
# Numbers per architecture, because seccomp filters on the raw number.
# The filter dispatches on AUDIT_ARCH first, so a 32-bit binary exec'd
# from a 64-bit jail gets its own table rather than an allow-all or a
# kill. An architecture with no table gets EPERM for everything, which
# refuses the spawn in effect: a jail that cannot name the syscalls it
# blocks must not claim to block them.
_SECCOMP_BLOCKED: dict[str, tuple[int, ...]] = {
    # x86_64
    "x86_64": (
        86,  # link
        265,  # linkat
        165,  # mount
        166,  # umount2
        155,  # pivot_root
        428,  # open_tree
        429,  # move_mount
        430,  # fsopen
        431,  # fsconfig
        432,  # fsmount
        433,  # fspick
        272,  # unshare
        308,  # setns
        248,  # add_key
        249,  # request_key
        250,  # keyctl
        321,  # bpf
        246,  # kexec_load
        320,  # kexec_file_load
        175,  # init_module
        313,  # finit_module
        176,  # delete_module
        174,  # create_module (obsolete)
        169,  # reboot
        167,  # swapon
        168,  # swapoff
        163,  # acct
        170,  # sethostname
        171,  # setdomainname
        227,  # clock_settime
        164,  # settimeofday
        305,  # clock_adjtime
        159,  # adjtimex
        304,  # open_by_handle_at
        172,  # iopl
        173,  # ioperm
        156,  # _sysctl
    ),
    # i386
    "i386": (
        9,  # link
        303,  # linkat
        21,  # mount
        52,  # umount2
        218,  # pivot_root
        428,
        429,
        430,
        431,
        432,
        433,  # open_tree..fspick (asm-generic numbers)
        310,  # unshare
        346,  # setns
        286,  # add_key
        287,  # request_key
        288,  # keyctl
        357,  # bpf
        283,  # kexec_load
        388,  # kexec_file_load
        128,  # init_module
        350,  # finit_module
        129,  # delete_module
        127,  # create_module
        88,  # reboot
        87,  # swapon
        115,  # swapoff
        51,  # acct
        74,  # sethostname
        121,  # setdomainname
        264,  # clock_settime
        79,  # settimeofday
        343,  # clock_adjtime
        124,  # adjtimex
        342,  # open_by_handle_at
        110,  # iopl
        101,  # ioperm
        149,  # _sysctl
    ),
    # aarch64 and riscv64 share the asm-generic numbering for every
    # syscall on this list. There is no plain `link`, only linkat.
    "generic64": (
        37,  # linkat
        40,  # mount
        39,  # umount2
        41,  # pivot_root
        428,
        429,
        430,
        431,
        432,
        433,
        97,  # unshare
        268,  # setns
        217,  # add_key
        218,  # request_key
        219,  # keyctl
        280,  # bpf
        104,  # kexec_load
        294,  # kexec_file_load
        105,  # init_module
        273,  # finit_module
        106,  # delete_module
        142,  # reboot
        224,  # swapon
        225,  # swapoff
        89,  # acct
        161,  # sethostname
        162,  # setdomainname
        112,  # clock_settime
        170,  # settimeofday
        266,  # clock_adjtime
        171,  # adjtimex
        265,  # open_by_handle_at
    ),
    # arm (32-bit)
    "arm": (
        9,  # link
        330,  # linkat
        21,  # mount
        52,  # umount2
        218,  # pivot_root
        428,
        429,
        430,
        431,
        432,
        433,
        337,  # unshare
        375,  # setns
        309,  # add_key
        310,  # request_key
        311,  # keyctl
        386,  # bpf
        347,  # kexec_load
        401,  # kexec_file_load
        128,  # init_module
        379,  # finit_module
        129,  # delete_module
        88,  # reboot
        87,  # swapon
        115,  # swapoff
        51,  # acct
        74,  # sethostname
        121,  # setdomainname
        264,  # clock_settime
        79,  # settimeofday
        343,  # clock_adjtime
        124,  # adjtimex
        370,  # open_by_handle_at
    ),
}

# AUDIT_ARCH values (EM_* with the 64-bit / little-endian flags) -> table.
_SECCOMP_ARCHES: tuple[tuple[int, str], ...] = (
    (0xC000003E, "x86_64"),  # AUDIT_ARCH_X86_64
    (0x40000003, "i386"),  # AUDIT_ARCH_I386
    (0xC00000B7, "generic64"),  # AUDIT_ARCH_AARCH64
    (0xC00000F3, "generic64"),  # AUDIT_ARCH_RISCV64
    (0x40000028, "arm"),  # AUDIT_ARCH_ARM
)

# struct seccomp_data offsets: nr at 0, arch at 4.
_SECCOMP_DATA_NR = 0
_SECCOMP_DATA_ARCH = 4
# BPF opcodes used below (linux/bpf_common.h, linux/filter.h).
_BPF_LD_W_ABS = 0x20  # BPF_LD | BPF_W | BPF_ABS
_BPF_JMP_JEQ_K = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_BPF_JMP_JGE_K = 0x35  # BPF_JMP | BPF_JGE | BPF_K
_BPF_JMP_JA = 0x05  # BPF_JMP | BPF_JA
_BPF_RET_K = 0x06  # BPF_RET | BPF_K
_SECCOMP_RET_ALLOW = 0x7FFF0000
_SECCOMP_RET_ERRNO = 0x00050000
_EPERM = 1
# x32 syscalls carry this bit on an AUDIT_ARCH_X86_64 dispatch; none of
# them is on any table above, so the whole x32 range is refused.
_X32_SYSCALL_BIT = 0x40000000


def seccomp_program() -> list[tuple[int, int, int, int]]:
    """The classic-BPF filter as (code, jt, jf, k) instructions. Pure.

    Shape: load arch, dispatch to that arch's section, load nr, refuse
    the blocked numbers with EPERM, allow the rest. Unknown arch refuses
    everything. Jump offsets are 8-bit, so each section is laid out and
    measured rather than assumed; the builder raises if a table ever
    outgrows a jump, instead of emitting a filter the kernel rejects
    (or worse, one that lands mid-section).
    """
    # Sections in first-use order, deduped (aarch64/riscv64 share one).
    tables: list[str] = []
    for _arch, table in _SECCOMP_ARCHES:
        if table not in tables:
            tables.append(table)

    # Section sizes: LD nr, [x32 JGE], one JEQ per blocked number, RET ALLOW.
    def section_size(table: str) -> int:
        return 1 + (1 if table == "x86_64" else 0) + len(_SECCOMP_BLOCKED[table]) + 1

    dispatch = 1 + len(_SECCOMP_ARCHES)  # LD arch + one JEQ per arch
    # After dispatch: RET EPERM (unknown arch), then the sections, then a
    # shared RET EPERM every blocked match jumps to.
    starts: dict[str, int] = {}
    cursor = dispatch + 1
    for table in tables:
        starts[table] = cursor
        cursor += section_size(table)
    deny_at = cursor

    program: list[tuple[int, int, int, int]] = [
        (_BPF_LD_W_ABS, 0, 0, _SECCOMP_DATA_ARCH)
    ]
    for index, (arch, table) in enumerate(_SECCOMP_ARCHES):
        here = 1 + index
        program.append((_BPF_JMP_JEQ_K, starts[table] - here - 1, 0, arch))
    program.append((_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | _EPERM))
    for table in tables:
        start = starts[table]
        program.append((_BPF_LD_W_ABS, 0, 0, _SECCOMP_DATA_NR))
        here = start + 1
        if table == "x86_64":
            program.append((_BPF_JMP_JGE_K, deny_at - here - 1, 0, _X32_SYSCALL_BIT))
            here += 1
        for number in _SECCOMP_BLOCKED[table]:
            program.append((_BPF_JMP_JEQ_K, deny_at - here - 1, 0, number))
            here += 1
        program.append((_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW))
    program.append((_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | _EPERM))
    for _code, jt, jf, _k in program:
        if jt > 255 or jf > 255:  # pragma: no cover - table-size guard
            raise ValueError("seccomp program outgrew an 8-bit BPF jump")
    return program


def _install_seccomp() -> str | None:
    """Install `seccomp_program()`. Error string or None.

    prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER) rather than the seccomp(2)
    syscall: same filter, one less number to name per arch. Requires
    no_new_privs (the caller sets it) or CAP_SYS_ADMIN.
    """
    import ctypes
    import os
    import struct

    program = seccomp_program()
    blob = b"".join(struct.pack("HBBI", code, jt, jf, k) for code, jt, jf, k in program)
    buffer = ctypes.create_string_buffer(blob, len(blob))

    class SockFprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    fprog = SockFprog(len=len(program), filter=ctypes.cast(buffer, ctypes.c_void_p))
    libc = _libc()
    # PR_SET_SECCOMP = 22, SECCOMP_MODE_FILTER = 2.
    if libc.prctl(22, 2, ctypes.byref(fprog), 0, 0) != 0:
        errno = ctypes.get_errno()
        return f"prctl(PR_SET_SECCOMP): {os.strerror(errno)} (errno {errno})"
    return None


# Spawn rlimits, applied by the launcher before exec. Ceilings only: a
# soft limit already below the ceiling is left alone, and the hard limit
# is never raised. Sized for a coding agent, not a batch job: enough fds
# and processes for a build, a file-size ceiling that stops a runaway
# write filling the workspace disk in one file, and no core dumps (a core
# of the agent process is a copy of whatever credential it held, left in
# the workspace). No CPU or address-space limit: turn timeouts bound the
# first, and the CLIs' virtual reservations make the second a false kill.
_RLIMIT_CAPS = {
    "RLIMIT_CORE": 0,
    "RLIMIT_NOFILE": 8192,
    "RLIMIT_NPROC": 8192,
    "RLIMIT_FSIZE": 8 * 1024**3,
}


def _apply_rlimits() -> list[str]:
    """Lower soft rlimits to `_RLIMIT_CAPS`. Failures listed, not fatal.

    A limit that cannot be set is defense-in-depth missing, not a
    boundary claim broken, so the caller warns and continues -- unlike
    seccomp, where continuing would run the agent under a filter the
    jail said it had.
    """
    import resource

    failures: list[str] = []
    for name, cap in _RLIMIT_CAPS.items():
        limit = getattr(resource, name, None)
        if limit is None:
            continue
        try:
            soft, hard = resource.getrlimit(limit)
            ceiling = cap if hard == resource.RLIM_INFINITY else min(cap, hard)
            if soft == resource.RLIM_INFINITY or soft > ceiling:
                resource.setrlimit(limit, (ceiling, hard))
        except (OSError, ValueError) as exc:
            failures.append(f"{name}: {exc}")
    return failures


def _noexec_launcher(argv: list[str]) -> int:
    """`--taint-noexec [--harden] [--force-landlock] [--noexec-rw PATH ...] -- COMMAND...`

    `--harden` is the always-on half (seccomp, rlimits, capability drop);
    the noexec paths are present only when taint roots are visible. A
    bare invocation with neither is still refused: it would be a launcher
    that claims a boundary and builds none.
    """
    import os
    import sys

    paths: list[tuple[str, bool]] = []
    force_landlock = False
    harden = False
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            index += 1
            break
        if arg in ("--noexec-rw", "--noexec-ro") and index + 1 < len(argv):
            paths.append((argv[index + 1], arg == "--noexec-rw"))
            index += 2
            continue
        if arg == _HARDEN_FLAG:
            harden = True
            index += 1
            continue
        if arg == "--force-landlock":
            # Skip the remount and apply Landlock. jail_argv emits it
            # when the host denies capabilities inside bwrap; tests use
            # it to exercise the fallback where the remount would work.
            force_landlock = True
            index += 1
            continue
        print(f"sandbox: unknown noexec launcher argument {arg!r}", file=sys.stderr)
        return 2
    command = argv[index:]
    if not command or (not paths and not harden):
        print(
            "sandbox: launcher needs --harden or taint paths, and a command",
            file=sys.stderr,
        )
        return 2

    libc = _libc()
    # Landlock's restrict_self requires it, and it closes the setuid /
    # file-capability route back to CAP_SYS_ADMIN after the drop below.
    # The unprivileged bwrap shape already runs with it set.
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        import ctypes

        errno = ctypes.get_errno()
        print(
            f"sandbox: prctl(PR_SET_NO_NEW_PRIVS): {os.strerror(errno)}; "
            "refusing to start the agent",
            file=sys.stderr,
        )
        return 126

    failures = (
        ["forced landlock fallback"]
        if force_landlock
        else _remount_noexec(paths)
        if paths
        else []
    )
    if failures:
        error = _landlock_deny_execute(paths)
        if error is not None:
            print(
                "sandbox: cannot make tainted paths non-executable inside "
                f"the jail ({'; '.join(failures)}; {error}); refusing to "
                "start the agent. Repair the taint registry, clear the "
                "taint with approval, or set security.taint to warn/off "
                "deliberately.",
                file=sys.stderr,
            )
            return 126
        print(
            "sandbox: mount noexec unavailable "
            f"({'; '.join(failures)}); applied Landlock execute deny for "
            f"{[root for root, _writable in paths]} instead. Note: under "
            "Landlock, new files created directly in a taint root's "
            "ancestor directories will not execute.",
            file=sys.stderr,
        )
    if harden:
        for failure in _apply_rlimits():
            print(
                f"sandbox: could not apply rlimit {failure}; continuing "
                "without that ceiling",
                file=sys.stderr,
            )
        # After the remount above: the filter blocks mount(2), including
        # the launcher's own. Before the capability drop is fine either
        # way (prctl/capset are not blocked), and no_new_privs is already
        # set, which is what lets an unprivileged process install it.
        error = _install_seccomp()
        if error is not None:
            print(
                f"sandbox: cannot install the seccomp filter ({error}); "
                "refusing to start the agent without the hardlink and "
                "namespace-escape syscall deny",
                file=sys.stderr,
            )
            return 126
    error = _drop_capabilities()
    if error is not None:
        print(
            f"sandbox: cannot drop capabilities ({error}); refusing to "
            "start the agent with CAP_SYS_ADMIN over its mount namespace",
            file=sys.stderr,
        )
        return 126
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        print(f"sandbox: cannot exec {command[0]}: {exc}", file=sys.stderr)
        return 127 if exc.errno == 2 else 126  # ENOENT
    return 126  # unreachable; execvp either replaces us or raises


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - entry point
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != _LAUNCHER_FLAG:
        print(
            "sandbox_linux is a library; its only entry point is the "
            f"in-jail {_LAUNCHER_FLAG} launcher",
            file=sys.stderr,
        )
        return 2
    return _noexec_launcher(args[1:])


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
