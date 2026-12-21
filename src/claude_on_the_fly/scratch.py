"""Per-chat scratch directories: where a turn puts large working trees.

The jail scans a workspace for nested repositories before every jailed turn, so
its cost grows with the workspace: about 2 s for the largest one measured, 98,056
directories. Agents filled workspaces with cloned source, review snapshots and
test environments, because the workspace is the one place that is private to the
chat and kept between turns. A scratch directory keeps both properties and sits
outside the workspace, so the scan never walks it.

`DATA_DIR/workspaces/slack/dm/U1` gets `DATA_DIR/scratch/slack/dm/U1`, exported
to the turn as `COTF_SCRATCH`. A jailed turn is granted its own scratch
directory and no other.

The scan exists because an operator may run git in a workspace later, outside
the jail, and a planted `.git/hooks` would then run unjailed. Nobody runs git in
a scratch directory outside a turn; a hook planted there runs only in a later
jailed turn of the same chat. An operator who does run git there by hand takes
that risk back.

A daily sweep (`scratch_retention_days` in cron.yaml, 14 by default) removes
each top-level entry nothing inside of has changed for that long, and a chat
directory left empty and unused. It removes whole trees, unlike the workspace
sweep, which keeps git trees and notes: scratch holds nothing meant to last.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path

ENV = "COTF_SCRATCH"
# Written by `ensure` and touched on every turn: it marks a directory cotf made,
# and its mtime is when the chat last used its scratch.
MARKER = ".cotf-scratch"
ROOT_NAME = "scratch"


class ScratchRefused(ValueError):
    """A scratch path is planted or foreign; the turn fails rather than use it.

    The scratch tree sits under the data dir, which a jailed turn cannot write,
    but an unjailed turn (or another local process) can plant a symlink at
    `scratch/`, an intermediate component, the leaf, or the marker. Following
    one would hand the chat a grant over wherever it points -- and `ensure`
    would chmod and touch through it. Callers deliberately do not catch this:
    the turn fails closed and the operator removes the plant.
    """


def directory_for(workspace: Path, data_dir: Path) -> Path | None:
    """The chat's scratch directory, or None for a directory that is no chat's."""
    workspaces = (data_dir / "workspaces").resolve()
    resolved = workspace.resolve()
    if resolved == workspaces or not resolved.is_relative_to(workspaces):
        return None
    return data_dir.resolve() / ROOT_NAME / resolved.relative_to(workspaces)


def _refused(path: Path, why: str) -> ScratchRefused:
    return ScratchRefused(
        f"scratch: {path} {why}; refusing to use it as a chat's scratch "
        "directory. Remove it and retry."
    )


# Attempts at open-or-create before a marker that keeps vanishing is an error.
_MARKER_ATTEMPTS = 8


def open_marker(
    path: Path | str,
    *,
    dir_fd: int | None = None,
    flags: int = os.O_RDWR,
) -> int:
    """Open a marker file, creating it (0600) if missing. Returns the fd.

    Never `O_CREAT` without `O_EXCL` on a name several callers share: on
    APFS, concurrent `open(O_CREAT)` of one new name can fail with ENOENT
    although the directory exists, and callers read that as a planted marker
    and refuse the turn. Instead: open the existing file; if it is missing,
    create it exclusively; if a concurrent caller created it first, open
    theirs. `O_NOFOLLOW | O_NONBLOCK` always: a planted link is refused, a
    planted FIFO does not block. The caller still checks what it opened.
    """
    base = flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    for _attempt in range(_MARKER_ATTEMPTS):
        try:
            return os.open(path, base, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        try:
            return os.open(path, base | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            continue
    raise FileNotFoundError(f"{path} kept vanishing while being opened")


def ensure(workspace: Path, data_dir: Path | None = None) -> Path | None:
    """Create the chat's scratch directory and mark this turn's use of it.

    Walked component by component with `dir_fd` + `O_NOFOLLOW`, never by
    path: `mkdir(parents=True)` / `chmod` / `touch` all follow a symlink
    planted at any component, which would chmod the victim, write the marker
    into it, and then grant the chat that tree. A planted link, a file where
    a directory belongs, another user's directory, or a marker that is not a
    regular file of ours raises `ScratchRefused` and fails the turn. The
    data dir itself is resolved first and trusted: it is the operator's, and
    `directory_for` already defines the mapping in resolved terms.
    """
    if data_dir is None:
        # Deferred: agent imports sandbox, which imports this module.
        from claude_on_the_fly.agent import DATA_DIR

        data_dir = DATA_DIR
    target = directory_for(workspace, data_dir)
    if target is None:
        return None
    root = data_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        current = root
        for part in target.relative_to(root).parts:
            current = current / part
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700, dir_fd=fd)
            try:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=fd,
                )
            except OSError as exc:
                # ELOOP: a planted link. ENOTDIR: a file in the way. EACCES:
                # somebody else's directory. All three are plants as far as
                # this chat's grant is concerned.
                raise _refused(
                    current, f"is not a directory this daemon can open ({exc})"
                ) from exc
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != os.getuid():
                raise _refused(current, f"is owned by uid {info.st_uid}")
            # Tighten every layer, not just the leaf: a loose intermediate
            # lets another local user swap the leaf for a link between turns.
            os.fchmod(fd, 0o700)
        try:
            marker = open_marker(MARKER, dir_fd=fd)
        except OSError as exc:
            raise _refused(
                target / MARKER, f"is not a marker this daemon can open ({exc})"
            ) from exc
        try:
            info = os.fstat(marker)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise _refused(
                    target / MARKER, "is not a regular file owned by this daemon"
                )
            os.utime(marker)
        finally:
            os.close(marker)
    finally:
        os.close(fd)
    return target


def check(workspace: Path, data_dir: Path, *, require: bool = False) -> Path | None:
    """The chat's scratch directory if it is really there, else None.

    The read-only counterpart of `ensure`, for the grant paths: it creates
    nothing and chmods nothing, it only refuses. Every component from
    `scratch/` down must `lstat` as a real directory owned by this daemon; a
    planted link, a file, or a foreign directory raises `ScratchRefused`
    wherever it is found, including from the guidance and audit paths that
    merely *describe* the grants -- describing a grant over a planted link
    as if it were the chat's own directory is how the plant gets used.

    Absence is different from a plant. Guidance is built before `ensure`
    runs, so a chat whose scratch does not exist yet must read as "no
    scratch to grant" (None), not as a refusal. `require=True` is for the
    callers that run after `ensure` in the same wrap: there, a directory
    that vanished is tampering, and it refuses too.
    """
    target = directory_for(workspace, data_dir)
    if target is None:
        return None
    root = data_dir.resolve()
    current = root
    for part in target.relative_to(root).parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if require:
                raise ScratchRefused(
                    f"scratch: {target} was ensured for this turn but "
                    f"{current} is missing; refusing to grant a vanished "
                    "directory. Retry the turn."
                ) from None
            return None
        except OSError as exc:
            raise _refused(current, f"cannot be inspected ({exc})") from exc
        if stat.S_ISLNK(info.st_mode):
            raise _refused(current, "is a symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise _refused(current, "is not a directory")
        if info.st_uid != os.getuid():
            raise _refused(current, f"is owned by uid {info.st_uid}")
    return target


def sweep(
    data_dir: Path,
    days: int,
    *,
    apply: bool = False,
    stopping: Callable[[], bool] | None = None,
) -> tuple[int, int]:
    """Count (or remove) entries unused for `days`: (entries, bytes in them)."""
    if days < 1:
        raise ValueError("Retention days must be positive")
    root = data_dir / ROOT_NAME
    if root.is_symlink():
        raise ValueError(f"{root} is a symlink; refusing to sweep through it")
    if not root.is_dir():
        return 0, 0
    if apply and not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError(
            "shutil.rmtree on this platform follows symlinks; refusing to sweep"
        )
    cutoff = time.time() - days * 86400
    device = root.stat().st_dev
    removed = size = 0
    for chat in _chat_directories(root, device):
        if stopping and stopping():
            break
        for entry in sorted(chat.iterdir()):
            if entry.name == MARKER:
                continue
            if stopping and stopping():
                return removed, size
            newest, entry_bytes = _newest_change(entry)
            if newest >= cutoff:
                continue
            if apply:
                _remove(entry)
            removed += 1
            size += entry_bytes
        if apply:
            _remove_if_abandoned(chat, cutoff)
    return removed, size


def _chat_directories(root: Path, device: int) -> list[Path]:
    """Every directory `ensure` made, without descending into one."""
    found: list[Path] = []
    for folder, dirs, files in os.walk(root, followlinks=False):
        here = Path(folder)
        if here.stat().st_dev != device:
            dirs.clear()
            continue
        if MARKER in files:
            found.append(here)
            dirs.clear()
    return found


def _newest_change(entry: Path) -> tuple[float, int]:
    """The latest mtime anywhere in `entry`, links not followed, and its bytes."""
    info = entry.lstat()
    newest, total = info.st_mtime, 0
    if stat.S_ISREG(info.st_mode):
        return newest, info.st_size
    if not stat.S_ISDIR(info.st_mode):
        return newest, 0
    for folder, dirs, files in os.walk(entry, followlinks=False):
        for name in dirs + files:
            child = os.lstat(os.path.join(folder, name))
            newest = max(newest, child.st_mtime)
            if stat.S_ISREG(child.st_mode):
                total += child.st_size
    return newest, total


def _remove(entry: Path) -> None:
    if entry.is_dir() and not entry.is_symlink():
        shutil.rmtree(entry)
    else:
        entry.unlink(missing_ok=True)


def _remove_if_abandoned(chat: Path, cutoff: float) -> None:
    """Drop a chat directory holding only its marker, unused since `cutoff`."""
    marker = chat / MARKER
    if [path.name for path in chat.iterdir()] != [MARKER]:
        return
    if marker.lstat().st_mtime >= cutoff:
        return
    marker.unlink()
    chat.rmdir()
